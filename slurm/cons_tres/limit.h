#include "rank.h"
/* Only the real scheduling pass uses this filter. Read live GRES allocations
 * under the controller job/node locks; a telemetry interval can span many starts. */
static unsigned lab_idle_mask(const char *node)
{
    char data[2048],*save=NULL,*row;
    long stamp, observed;
    int count;
    time_t now=time(NULL);
    char path[160];
    if(strlen(node)>70 || strchr(node,'/'))return 0;
    snprintf(path,sizeof(path),LAB_DIR "%s.slots",node);
    if(!lab_read(path,data,sizeof(data))) return 0;
    row=strtok_r(data,"\n",&save);
    if(!row || sscanf(row,"v1 %ld %ld %d",&stamp,&observed,&count)!=3 ||
       count<1 || count>32 || stamp<now-30 || stamp>now+5 || observed<now-60 ||
       observed>now+5) return 0;
    unsigned idle=0;
    for(int i=0;i<count;i++){
        int t,shards,n,mode,free_mb,watts,cap,sm;
        row=strtok_r(NULL,"\n",&save);
        if(!row || sscanf(row,"%d %d %d %d %d %d %d %d",&t,&shards,&n,&mode,
                           &free_mb,&watts,&cap,&sm)!=8 || t!=i) return 0;
        /* External status is the final field of the new 25-column feed.
         * Unverified cards must not relax a per-account physical card cap. */
        char *external = strrchr(row, ' ');
        if(!shards && !n && mode==0 && cap>0 && watts>=0 && sm>=0 && sm<=100 &&
           free_mb>=0 && external && (!strcmp(external," 0") || !strcmp(external," 2")))
            idle|=1U<<i;
    }
    return idle & ~lab_reserved_mask(node);
}

/* Cluster nodes are homogeneous. Identical Slurm types on different
 * hosts share a single model floor. Untyped nodes use their own name. */
static const char *lab_card_model(node_record_t *nr)
{
    const char *model=nr->name;
    if(!nr->gres_list)return model;
    list_itr_t *it=list_iterator_create(nr->gres_list);
    gres_state_t *gs;
    while((gs=list_next(it))){
        if(!gs->gres_name || strcmp(gs->gres_name,"gpu"))continue;
        gres_node_state_t *g=gs->gres_data;
        if(g && g->type_cnt==1 && g->type_name && g->type_name[0] && g->type_name[0][0])
            model=g->type_name[0];
        break;
    }
    list_iterator_destroy(it);
    return model;
}

/* Use the same bound primary account as lab-submit. Never count dispatcher UID
 * as a person. An existing allocation contributes once per (node, GRES index). */
static unsigned lab_allowed_cards_for(job_record_t *job,const char *node,uint64_t demand)
{
    if(!job->account || strncmp(job->account,"u_",2)) return ~0U;
    unsigned masks[LAB_MAX_CARDS]={0}, used=0, loans=0;
    struct lab_card cards[LAB_MAX_CARDS];
    bool incomplete=false;
    int idx;
    node_record_t *nr;
    for(idx=0;(nr=next_node(&idx));idx++){
        if(idx<LAB_MAX_CARDS && !IS_NODE_DOWN(nr) && !IS_NODE_DRAIN(nr) &&
           !IS_NODE_NO_RESPOND(nr) && !IS_NODE_FAIL(nr) &&
           (IS_NODE_IDLE(nr)||IS_NODE_MIXED(nr)||IS_NODE_ALLOCATED(nr)))
            masks[idx]=lab_idle_mask(nr->name);
    }
    if(!job_list) return 0;
    list_itr_t *it=list_iterator_create(job_list);
    job_record_t *j;
    while((j=list_next(it))){
        if(j==job || !j->node_bitmap || !j->gres_list_alloc ||
           !(IS_JOB_RUNNING(j)||IS_JOB_SUSPENDED(j)||IS_JOB_COMPLETING(j)||
             IS_JOB_CONFIGURING(j))) continue;
        bool loan=j->admin_comment && !strncmp(j->admin_comment,"lv1:",4);
        bool mine=j->account && !strcmp(j->account,job->account);
        int k=0;
        for(idx=0;(nr=next_node_bitmap(j->node_bitmap,&idx));idx++,k++){
            if(!mine && !loan && (idx>=LAB_MAX_CARDS || !masks[idx]))continue;
            const char *model=mine ? lab_card_model(nr) : NULL;
            list_itr_t *gi=list_iterator_create(j->gres_list_alloc);
            gres_state_t *gs;
            while((gs=list_next(gi))){
                if(!gs->gres_name || (strcmp(gs->gres_name,"shard") &&
                   strcmp(gs->gres_name,"gpu"))) continue;
                gres_job_state_t *g=gs->gres_data;
                if(!g || k>=g->node_cnt || !g->gres_bit_alloc || !g->gres_bit_alloc[k]){
                    if(idx<LAB_MAX_CARDS)masks[idx]=0;
                    if(loan && !strcmp(nr->name,node)) loans=~0U;
                    if(mine) incomplete=true;
                    continue;
                }
                bitstr_t *bits=g->gres_bit_alloc[k];
                for(int t=0;t<32 && t<bit_size(bits);t++){
                    if(!bit_test(bits,t))continue;
                    if(idx<LAB_MAX_CARDS)masks[idx]&=~(1U<<t);
                    if(loan && !strcmp(nr->name,node))loans|=1U<<t;
                    if(!mine)continue;
                    struct lab_card item={idx,t,j->start_time,j->job_id,
                                          !strcmp(nr->name,node),model};
                    if(!lab_record(cards,&used,item))incomplete=true;
                }
            }
            list_iterator_destroy(gi);
        }
    }
    list_iterator_destroy(it);
    unsigned idle=0;
    for(unsigned i=0;i<LAB_MAX_CARDS && idle<LAB_IDLE_RELAX;i++)
        for(unsigned bits=masks[i];bits;bits&=bits-1)idle++;
    return lab_retained(cards,used,idle,incomplete,demand) & ~loans;
}

static unsigned lab_allowed_cards(job_record_t *job,const char *node)
{
    return lab_allowed_cards_for(job,node,1);
}
