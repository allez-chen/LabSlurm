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

/* During accounting outages the broker uses the lab account. Never
 * aggregate every dispatcher job under the shared fallback identity. */
static bool lab_owner_key(job_record_t *job, char *key, size_t size)
{
    if (!job->account) return false;
    if (!strncmp(job->account, "u_", 2)) {
        if (strlen(job->account) >= size) return false;
        strcpy(key, job->account);
        return true;
    }
    if (strcmp(job->account, "lab") || !job->comment ||
        strncmp(job->comment, "LAB_OWNER=", 10)) return false;
    const char *name = job->comment + 10;
    size_t len = strcspn(name, ";");
    if (!len || name[len] != ';' || len + 3 > size) return false;
    memcpy(key, "u_", 2);
    for (size_t i = 0; i < len; i++)
        key[i+2] = (name[i] >= 'A' && name[i] <= 'Z') ? name[i] + 32 : name[i];
    key[len+2] = 0;
    return true;
}

/* Use the same bound primary account as lab-submit. Never count dispatcher UID
 * as a person. An existing allocation contributes once per (node, GRES index). */
static unsigned lab_limits(job_record_t *job,const char *node,uint64_t demand,
                           unsigned *spare,unsigned *incumbents)
{
    if(spare)*spare=0;
    if(incumbents)*incumbents=0;
    char epoch[32],tail;
    long since=0;
    if(incumbents && lab_read("/etc/slurm/lab-v09.since",epoch,sizeof(epoch)) &&
       sscanf(epoch,"%ld %c",&since,&tail)!=1)since=LONG_MAX;
    char owner[256], other[256];
    if (!lab_owner_key(job,owner,sizeof(owner)))
        return job->account && !strcmp(job->account,"lab") ? 0 : ~0U;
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
    /* Keep a borrowed view of running records only until this locked
     * invocation returns. Repeated account checks skip all pending history. */
    if(lab_frame && !lab_frame->active) {
        lab_frame->active=list_create(NULL);
        list_itr_t *all=list_iterator_create(job_list);
        job_record_t *entry;
        while((entry=list_next(all))) {
            if(entry->node_bitmap && entry->gres_list_alloc &&
               (IS_JOB_RUNNING(entry)||IS_JOB_SUSPENDED(entry)||
                IS_JOB_COMPLETING(entry)||IS_JOB_CONFIGURING(entry)))
                list_append(lab_frame->active,entry);
        }
        list_iterator_destroy(all);
    }
    list_itr_t *it=list_iterator_create(lab_frame ? lab_frame->active : job_list);
    job_record_t *j;
    while((j=list_next(it))){
        if(j==job || !j->node_bitmap || !j->gres_list_alloc ||
           !(IS_JOB_RUNNING(j)||IS_JOB_SUSPENDED(j)||IS_JOB_COMPLETING(j)||
             IS_JOB_CONFIGURING(j))) continue;
        bool loan=lab_loan_width(j->admin_comment)!=0;
        bool mine=lab_owner_key(j,other,sizeof(other)) && !strcmp(other,owner);
        int k=0;
        for(idx=0;(nr=next_node_bitmap(j->node_bitmap,&idx));idx++,k++){
            bool protect=incumbents && since && j->start_time<=since && !strcmp(nr->name,node);
            if(!mine && !loan && !protect && (idx>=LAB_MAX_CARDS || !masks[idx]))continue;
            list_itr_t *gi=list_iterator_create(j->gres_list_alloc);
            gres_state_t *gs;
            while((gs=list_next(gi))){
                if(!gs->gres_name || (strcmp(gs->gres_name,"shard") &&
                   strcmp(gs->gres_name,"gpu"))) continue;
                gres_job_state_t *g=gs->gres_data;
                if(!g || k>=g->node_cnt || !g->gres_bit_alloc || !g->gres_bit_alloc[k]){
                    if(idx<LAB_MAX_CARDS)masks[idx]=0;
                    if(loan && !strcmp(nr->name,node)) loans=~0U;
                    if(protect)*incumbents=~0U;
                    if(mine) incomplete=true;
                    continue;
                }
                bitstr_t *bits=g->gres_bit_alloc[k];
                for(int t=0;t<32 && t<bit_size(bits);t++){
                    if(!bit_test(bits,t))continue;
                    if(idx<LAB_MAX_CARDS)masks[idx]&=~(1U<<t);
                    if(loan && !strcmp(nr->name,node))loans|=1U<<t;
                    if(protect)*incumbents|=1U<<t;
                    if(!mine)continue;
                    struct lab_card item={idx,t,j->start_time,j->job_id,
                                          !strcmp(nr->name,node),NULL};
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
    unsigned normal=lab_retained(cards,used,idle,incomplete,demand);
    if(spare && !normal && !incomplete && demand==1 && used<=LAB_MAX_CARDS)
        *spare=~loans;
    return normal & ~loans;
}

static unsigned lab_allowed_cards_for(job_record_t *job,const char *node,uint64_t demand)
{
    return lab_limits(job,node,demand,NULL,NULL);
}

/* An arrival after the resource snapshot invalidates a surplus-only decision.
 * This scan is only reached for a matching, otherwise eligible ticket. */
static bool lab_quota_fresh(job_record_t *job, long stamp)
{
    if(!job_list)return false;
    list_itr_t *it=list_iterator_create(job_list);
    job_record_t *other;
    bool valid=true;
    while((other=list_next(it))){
        if(other!=job && IS_JOB_PENDING(other) && other->priority && other->details &&
           other->details->submit_time>=stamp && other->gres_list_req) {
            valid=false;
            break;
        }
    }
    list_iterator_destroy(it);
    return valid;
}

static unsigned lab_allowed_cards(job_record_t *job,const char *node)
{
    return lab_allowed_cards_for(job,node,1);
}

/* Reject a stale reservation immediately after an in-place GRES edit. */
static bool lab_whole_request(job_record_t *owner, unsigned count)
{
    if (!owner->gres_list_req) return false;
    list_itr_t *it=list_iterator_create(owner->gres_list_req);
    gres_state_t *gs;
    bool match=false;
    while ((gs=list_next(it))) {
        if (!gs->gres_name || strcmp(gs->gres_name,"gpu")) continue;
        gres_job_state_t *req=gs->gres_data;
        match=req && req->gres_per_node==count;
        break;
    }
    list_iterator_destroy(it);
    return match;
}

/* The planner cannot grant a stale or resized shared group. */
static bool lab_shared_request(job_record_t *owner, unsigned cards, unsigned width)
{
    if (!owner->gres_list_req || lab_option(owner->comment,"LAB_GPUS=",0)!=(int)cards ||
        lab_option(owner->comment,"LAB_MPS=",-1)!=0 || lab_loan_width(owner->admin_comment))
        return false;
    list_itr_t *it = list_iterator_create(owner->gres_list_req);
    gres_state_t *gs;
    bool match = false;
    while ((gs = list_next(it))) {
        if (!gs->gres_name || strcmp(gs->gres_name, "shard")) continue;
        gres_job_state_t *req = gs->gres_data;
        match = req && req->gres_per_node == (uint64_t)cards * width;
        break;
    }
    list_iterator_destroy(it);
    return match;
}
