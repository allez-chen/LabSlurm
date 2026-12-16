/* Per-request sharing test, in MiB. The peak includes current reservations.
 * A later Slurm allocation consumes the same headroom until the next sample. */
static bool lab_shared_ram(uint64_t total, uint64_t available, uint64_t sampled,
                           uint64_t allocated, uint64_t request, bool automatic, bool elastic)
{
    if (!total || total > UINT32_MAX || available > total || sampled > total ||
        allocated > total || !request || request > total)
        return false;
    uint64_t newer = allocated > sampled ? allocated - sampled : 0;
    if (available <= newer)
        return false;
    /* Compare in twentieths of MiB. E1 has a 1.2x cap, strict has a 1x cap. */
    uint64_t reserve = 4096 * 20 + (automatic ? total * 4 :
                                    total + request * (elastic ? 24 : 20));
    return (available - newer) * 20 > reserve;
}
