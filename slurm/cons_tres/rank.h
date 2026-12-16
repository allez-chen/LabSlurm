/* First live allocation per (node, GRES index). Multiple jobs on the same
 * card count once and a newer addition cannot make it appear younger. */
#define LAB_MAX_CARDS 128
#define LAB_ACCOUNT_CARDS 4U
#define LAB_NODE_CARDS 3U
#define LAB_IDLE_RELAX 2U
struct lab_card {
    int idx, gpu;
    time_t since;
    uint32_t job_id;
    bool here;
    const char *model;
};
static bool lab_older(struct lab_card a, struct lab_card b)
{
    if(a.since!=b.since) return a.since<b.since;
    if(a.job_id!=b.job_id) return a.job_id<b.job_id;
    if(a.idx!=b.idx) return a.idx<b.idx;
    return a.gpu<b.gpu;
}
static bool lab_record(struct lab_card *cards, unsigned *used,struct lab_card item)
{
    for(unsigned a=0;a<*used;a++){
        if(cards[a].idx!=item.idx || cards[a].gpu!=item.gpu)continue;
        if(lab_older(item,cards[a]))cards[a]=item;
        return true;
    }
    if(*used>=LAB_MAX_CARDS)return false;
    cards[(*used)++]=item;
    return true;
}
/* Restrict additions, never evict an incumbent. At a limit, another
 * compatible shard on a retained device costs no new physical card. */
static unsigned lab_retained(const struct lab_card *cards, unsigned used,
                             unsigned idle, bool incomplete, uint64_t demand)
{
    unsigned local = 0, here = 0;
    if (incomplete || !demand || demand > LAB_NODE_CARDS)
        return 0;
    for (unsigned i = 0; i < used; i++) {
        if (!cards[i].here)
            continue;
        local++;
        here |= 1U << cards[i].gpu;
    }
    /* A multi-GPU request needs this many distinct new devices. */
    bool busy = idle < LAB_IDLE_RELAX;
    if (demand > 1)
        return (local + demand <= LAB_NODE_CARDS &&
                (!busy || used + demand <= LAB_ACCOUNT_CARDS)) ? ~0U : 0;

    unsigned mask = local < LAB_NODE_CARDS ? ~0U : here;
    if (local > LAB_NODE_CARDS) {
        /* Old allocations may exceed the new local cap. Keep the newest three. */
        for (unsigned i = 0; i < used; i++) {
            if (!cards[i].here)
                continue;
            unsigned newer = 0;
            for (unsigned j = 0; j < used; j++)
                if (cards[j].here && lab_older(cards[i], cards[j]))
                    newer++;
            if (newer >= LAB_NODE_CARDS)
                mask &= ~(1U << cards[i].gpu);
        }
    }
    /* Idle capacity can waive ONLY the cluster limit. */
    if (!busy || used < LAB_ACCOUNT_CARDS)
        return mask;
    if (used == LAB_ACCOUNT_CARDS)
        return mask & here;

    /* Above the busy cap after an idle window: retain the newest card per
     * model, then fill remaining places by most recent first allocation. */
    bool keep[LAB_MAX_CARDS]={0};
    unsigned retained=0, global_here=0;
    for(unsigned a=0;a<used;a++){
        keep[a]=true;
        for(unsigned b=0;b<used;b++){
            if(lab_older(cards[a],cards[b]) &&
               !strcmp(cards[a].model,cards[b].model)){
                keep[a]=false;
                break;
            }
        }
        if(keep[a])retained++;
    }
    while(retained<LAB_ACCOUNT_CARDS){
        unsigned pick=used;
        for(unsigned a=0;a<used;a++)
            if(!keep[a] && (pick==used || lab_older(cards[pick],cards[a])))pick=a;
        if(pick==used)break;
        keep[pick]=true;
        retained++;
    }
    for(unsigned a=0;a<used;a++)
        if(keep[a] && cards[a].here)global_here|=1U<<cards[a].gpu;
    return global_here & mask;
}
