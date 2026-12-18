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
/* Admission tests the incumbent footprint, not footprint + request.
 * A single gang allocation can cross a threshold; the next scheduling
 * decision sees every allocated card. No running allocation is evicted. */
static unsigned lab_retained(const struct lab_card *cards, unsigned used,
                             unsigned idle, bool incomplete, uint64_t demand)
{
    if (incomplete || !demand || demand > 16 || used > LAB_MAX_CARDS)
        return 0;
    if (used >= LAB_ACCOUNT_CARDS && idle < LAB_IDLE_RELAX)
        return 0;
    unsigned local = 0;
    for (unsigned i = 0; i < used; i++)
        if (cards[i].here && ++local >= LAB_NODE_CARDS)
            return 0;
    return ~0U;
}
