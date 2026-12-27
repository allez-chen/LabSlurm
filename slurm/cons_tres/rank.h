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
/* Below the gates, preserve single-job threshold crossing. At either gate
 * a shard job may use only its own live shared devices on this node.
 * 'reusable' excludes exclusive, suspended, starting and completing jobs.
 * A whole-GPU request supplies zero. No running allocation is evicted. */
static unsigned lab_retained(const struct lab_card *cards, unsigned used,
                             unsigned idle, bool incomplete, uint64_t demand,
                             unsigned reusable)
{
    if (incomplete || !demand || demand > 16 || used > LAB_MAX_CARDS)
        return 0;
    unsigned local = 0;
    for (unsigned i = 0; i < used; i++) {
        if (!cards[i].here) continue;
        if (cards[i].gpu < 0 || cards[i].gpu >= 32) return 0;
        local |= 1U << cards[i].gpu;
    }
    if ((used >= LAB_ACCOUNT_CARDS && idle < LAB_IDLE_RELAX) ||
        (unsigned)__builtin_popcount(local) >= LAB_NODE_CARDS) {
        unsigned mask = local & reusable;
        return (uint64_t)__builtin_popcount(mask) >= demand ? mask : 0;
    }
    return ~0U;
}
