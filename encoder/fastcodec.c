/* Native CPU fast paths for GVX1 encoding.
 *
 * The Python/NumPy encoder remains the reference implementation.  These
 * routines reproduce its integer/floating-point results exactly and are
 * loaded through ctypes when available; any missing library falls back to
 * pure Python.  No GPU or non-baseline CPU feature is required.
 */
#include <stdint.h>
#include <string.h>
#include <float.h>

#define GW_W 240
#define GW_H 160
#define GW_TILE 8
#define GW_COLS 30
#define GW_ROWS 20
#define GW_NTILES 600

#define OP_SOLID 1
#define OP_RAW 2
#define OP_INTRA2 4
#define OP_INTRA4 5
#define OP_INTRA8 6
#define OP_INTRA16 7

/* MinGW builds plain baseline x86-64 functions; ELF targets can use GCC/Clang
 * target clones for runtime AVX2/FMA dispatch. */
#if defined(_WIN32)
#define GW_API __declspec(dllexport)
#define GW_TARGET_CLONES(...)
#else
#define GW_API
#define GW_TARGET_CLONES(...) __attribute__((target_clones(__VA_ARGS__)))
#endif

typedef struct {
    double dist;
    int32_t cost;
    int32_t op;
    int32_t payload_len;
    int32_t has_out;
    uint8_t payload[65];
    uint8_t out[64];
} FastCand;

typedef struct {
    int32_t n;
    FastCand c[6];
} FastCandList;

/* ------------------------------------------------------------------ */
/* Exact nearest-palette quantization (matches quantize_frame).        */
/* Palette colours and source pixels are 8-bit RGB, so squared RGB     */
/* distances are exact integers; scanning palette indices in ascending */
/* order with strict < preserves NumPy argmin tie-breaking.            */
/* ------------------------------------------------------------------ */

GW_API GW_TARGET_CLONES("default", "avx2")
void gw_quantize_frame(const uint8_t *rgb, int32_t n_pixels,
                       const uint8_t *pal_rgb, uint8_t *out)
{
    int32_t pr[256], pg[256], pb[256];
    for (int j = 0; j < 256; j++) {
        pr[j] = pal_rgb[j * 3];
        pg[j] = pal_rgb[j * 3 + 1];
        pb[j] = pal_rgb[j * 3 + 2];
    }
    for (int i = 0; i < n_pixels; i++) {
        int32_t r = rgb[i * 3];
        int32_t g = rgb[i * 3 + 1];
        int32_t b = rgb[i * 3 + 2];
        int32_t d[256];
        for (int j = 0; j < 256; j++) {
            int32_t dr = r - pr[j];
            int32_t dg = g - pg[j];
            int32_t db = b - pb[j];
            d[j] = dr * dr + dg * dg + db * db;
        }
        int32_t bestd = d[0];
        int best = 0;
        for (int j = 1; j < 256; j++) {
            if (d[j] < bestd) {
                bestd = d[j];
                best = j;
            }
        }
        out[i] = (uint8_t)best;
    }
}

/* ------------------------------------------------------------------ */
/* Exact per-tile shifted SSD search (matches _search_shifts_grid).    */
/* ------------------------------------------------------------------ */

GW_API void gw_search_shifts_grid(const uint8_t *target, const uint8_t *rec,
                           const int32_t *dist_tab,
                           int32_t min_dy, int32_t max_dy,
                           int32_t min_dx, int32_t max_dx,
                           int64_t *best_dist, int16_t *best_dx,
                           int16_t *best_dy)
{
    for (int ty = 0; ty < GW_ROWS; ty++) {
        for (int tx = 0; tx < GW_COLS; tx++) {
            const uint8_t *tp = target + (ty * GW_TILE) * GW_W + tx * GW_TILE;
            int64_t bd = INT64_MAX;
            int bdx = 0, bdy = 0;
            for (int dy = min_dy; dy <= max_dy; dy++) {
                int sy = ty * GW_TILE + dy;
                if (sy < 0 || sy + GW_TILE > GW_H)
                    continue;
                for (int dx = min_dx; dx <= max_dx; dx++) {
                    int sx = tx * GW_TILE + dx;
                    if (sx < 0 || sx + GW_TILE > GW_W)
                        continue;
                    const uint8_t *rp = rec + sy * GW_W + sx;
                    int32_t sum = 0;
                    for (int r = 0; r < GW_TILE; r++) {
                        const uint8_t *tr = tp + r * GW_W;
                        const uint8_t *rr = rp + r * GW_W;
                        sum += dist_tab[((int)tr[0] << 8) | rr[0]];
                        sum += dist_tab[((int)tr[1] << 8) | rr[1]];
                        sum += dist_tab[((int)tr[2] << 8) | rr[2]];
                        sum += dist_tab[((int)tr[3] << 8) | rr[3]];
                        sum += dist_tab[((int)tr[4] << 8) | rr[4]];
                        sum += dist_tab[((int)tr[5] << 8) | rr[5]];
                        sum += dist_tab[((int)tr[6] << 8) | rr[6]];
                        sum += dist_tab[((int)tr[7] << 8) | rr[7]];
                    }
                    if ((int64_t)sum < bd) {
                        bd = (int64_t)sum;
                        bdx = dx;
                        bdy = dy;
                    }
                }
            }
            int t = ty * GW_COLS + tx;
            best_dist[t] = bd;
            best_dx[t] = (int16_t)bdx;
            best_dy[t] = (int16_t)bdy;
        }
    }
}

/* ------------------------------------------------------------------ */
/* Exact intra candidate construction (matches _intra_candidates).      */
/* ------------------------------------------------------------------ */

static uint8_t pack_codes(const uint8_t *code, int K, uint8_t *dst)
{
    if (K == 2) {
        for (int b = 0; b < 8; b++) {
            uint8_t v = 0;
            for (int j = 0; j < 8; j++)
                v |= (uint8_t)((code[b * 8 + j] & 1) << j);
            dst[b] = v;
        }
        return 8;
    }
    if (K == 4) {
        for (int g = 0; g < 16; g++) {
            dst[g] = (uint8_t)((code[g * 4] & 3)
                               | ((code[g * 4 + 1] & 3) << 2)
                               | ((code[g * 4 + 2] & 3) << 4)
                               | ((code[g * 4 + 3] & 3) << 6));
        }
        return 16;
    }
    if (K == 8) {
        for (int g = 0; g < 8; g++) {
            uint32_t w = 0;
            for (int j = 0; j < 8; j++)
                w |= (uint32_t)(code[g * 8 + j] & 7) << (3 * j);
            dst[g * 3] = (uint8_t)(w & 0xff);
            dst[g * 3 + 1] = (uint8_t)((w >> 8) & 0xff);
            dst[g * 3 + 2] = (uint8_t)((w >> 16) & 0xff);
        }
        return 24;
    }
    /* K == 16, 4 bits per pixel, low nibble first. */
    for (int g = 0; g < 16; g++) {
        dst[g * 2] = (uint8_t)((code[g * 4] & 15)
                               | ((code[g * 4 + 1] & 15) << 4));
        dst[g * 2 + 1] = (uint8_t)((code[g * 4 + 2] & 15)
                                   | ((code[g * 4 + 3] & 15) << 4));
    }
    return 32;
}

static void set_candidate(FastCand *c, int cost, double dist, int op,
                          int payload_len, int has_out)
{
    c->cost = cost;
    c->dist = dist;
    c->op = op;
    c->payload_len = payload_len;
    c->has_out = has_out;
}

GW_API GW_TARGET_CLONES("default", "fma")
void gw_intra_tile(const uint8_t *flat, const float *pal_rgb_f,
                   const int32_t *pal_dist, FastCandList *res)
{
    uint8_t uniq[64];
    int counts[64];
    int cnt_all[256];
    memset(cnt_all, 0, sizeof(cnt_all));
    for (int i = 0; i < 64; i++)
        cnt_all[flat[i]]++;
    int U = 0;
    for (int i = 0; i < 256; i++) {
        if (cnt_all[i]) {
            uniq[U] = (uint8_t)i;
            counts[U] = cnt_all[i];
            U++;
        }
    }
    memset(res, 0, sizeof(*res));
    int n = 0;

    /* Solid candidate. */
    if (U == 1) {
        int c = uniq[0];
        FastCand *fc = &res->c[n++];
        set_candidate(fc, 2, 0.0, OP_SOLID, 2, 1);
        fc->payload[0] = OP_SOLID;
        fc->payload[1] = (uint8_t)c;
        memset(fc->out, c, 64);
        res->n = n;
        return;
    }

    double mean[3] = {0.0, 0.0, 0.0};
    for (int i = 0; i < U; i++) {
        const float *p = pal_rgb_f + uniq[i] * 3;
        mean[0] += (double)p[0] * counts[i];
        mean[1] += (double)p[1] * counts[i];
        mean[2] += (double)p[2] * counts[i];
    }
    mean[0] /= 64.0;
    mean[1] /= 64.0;
    mean[2] /= 64.0;
    int solid_c = 0;
    double solid_d2 = DBL_MAX;
    for (int i = 0; i < 256; i++) {
        const float *p = pal_rgb_f + i * 3;
        double d0 = (double)p[0] - mean[0];
        double d1 = (double)p[1] - mean[1];
        double d2 = (double)p[2] - mean[2];
        double d2s = d0 * d0 + d1 * d1 + d2 * d2;
        if (d2s < solid_d2) {
            solid_d2 = d2s;
            solid_c = i;
        }
    }
    int64_t solid_sdist = 0;
    for (int i = 0; i < U; i++)
        solid_sdist += (int64_t)pal_dist[(int)uniq[i] * 256 + solid_c] * counts[i];
    {
        FastCand *fc = &res->c[n++];
        set_candidate(fc, 2, (double)solid_sdist, OP_SOLID, 2, 1);
        fc->payload[0] = OP_SOLID;
        fc->payload[1] = (uint8_t)solid_c;
        memset(fc->out, (uint8_t)solid_c, 64);
    }

    static const int levels[4] = {2, 4, 8, 16};
    int first_exact = 0;
    for (int li = 0; li < 4; li++) {
        if (levels[li] >= U) {
            first_exact = levels[li];
            break;
        }
    }
    int kmax = (U > 16) ? 16 : 0;
    if (kmax == 0) {
        for (int li = 0; li < 4; li++)
            if (levels[li] < U)
                kmax = levels[li];
    }

    /* Greedy facility-location selection on exact weighted palette SSD. */
    double D[64][64];
    for (int i = 0; i < U; i++) {
        int ui = uniq[i];
        for (int j = 0; j < U; j++)
            D[i][j] = (double)pal_dist[ui * 256 + uniq[j]];
    }
    uint8_t greedy_cols[17][16];
    double greedy_dist[17];
    if (kmax) {
        int sel[16];
        int first = 0;
        double best_total = DBL_MAX;
        for (int j = 0; j < U; j++) {
            double total = 0.0;
            for (int i = 0; i < U; i++)
                total += D[i][j] * (double)counts[j];
            if (total < best_total) {
                best_total = total;
                first = j;
            }
        }
        sel[0] = first;
        double dmin[64];
        for (int i = 0; i < U; i++)
            dmin[i] = D[i][first];
        int lv_idx = 0;
        for (int step = 2; step <= kmax; step++) {
            double best_gain = -1.0;
            int best_j = 0;
            for (int j = 0; j < U; j++) {
                double gain = 0.0;
                for (int i = 0; i < U; i++) {
                    double diff = dmin[i] - D[i][j];
                    if (diff > 0.0)
                        gain += diff * (double)counts[i];
                }
                if (gain > best_gain) {
                    best_gain = gain;
                    best_j = j;
                }
            }
            sel[step - 1] = best_j;
            for (int i = 0; i < U; i++)
                if (D[i][best_j] < dmin[i])
                    dmin[i] = D[i][best_j];
            while (lv_idx < 4 && levels[lv_idx] < step)
                lv_idx++;
            if (lv_idx < 4 && levels[lv_idx] == step) {
                int K = step;
                for (int k = 0; k < K; k++)
                    greedy_cols[K][k] = uniq[sel[k]];
                double dist = 0.0;
                for (int i = 0; i < U; i++)
                    dist += dmin[i] * (double)counts[i];
                greedy_dist[K] = dist;
            }
        }
    }

    int pts2[64];
    for (int i = 0; i < U; i++) {
        const float *p = pal_rgb_f + uniq[i] * 3;
        int a = (int)p[0], b = (int)p[1], c = (int)p[2];
        pts2[i] = a * a + b * b + c * c;
    }
    int pal2[256];
    for (int i = 0; i < 256; i++) {
        const float *p = pal_rgb_f + i * 3;
        int a = (int)p[0], b = (int)p[1], c = (int)p[2];
        pal2[i] = a * a + b * b + c * c;
    }
    uint8_t uid[64];
    for (int i = 0; i < 64; i++) {
        int lo = 0, hi = U;
        int v = flat[i];
        while (lo < hi) {
            int mid = (lo + hi) >> 1;
            if (uniq[mid] < v) lo = mid + 1;
            else hi = mid;
        }
        uid[i] = (uint8_t)lo;
    }

    uint8_t code[64];
    for (int li = 0; li < 4; li++) {
        int K = levels[li];
        int exact = (first_exact != 0 && K == first_exact);
        if (!exact && K >= U)
            continue;
        if (first_exact != 0 && K > first_exact)
            continue;
        uint8_t cols[16];
        double dist;
        if (K < U) {
            uint8_t gcols[16];
            for (int k = 0; k < K; k++)
                gcols[k] = greedy_cols[K][k];
            dist = greedy_dist[K];

            /* Weighted k-means in RGB, then snap centroids to palette. */
            float cents[16][3];
            for (int k = 0; k < K; k++) {
                const float *p = pal_rgb_f + gcols[k] * 3;
                cents[k][0] = p[0];
                cents[k][1] = p[1];
                cents[k][2] = p[2];
            }
            int lab[64];
            for (int it = 0; it < 4; it++) {
                float cents2[16];
                for (int k = 0; k < K; k++)
                    cents2[k] = cents[k][0] * cents[k][0]
                                + cents[k][1] * cents[k][1]
                                + cents[k][2] * cents[k][2];
                for (int i = 0; i < U; i++) {
                    const float *p = pal_rgb_f + uniq[i] * 3;
                    float bestd = FLT_MAX;
                    int bestk = 0;
                    for (int k = 0; k < K; k++) {
                        float dot = __builtin_fmaf(
                            p[2], cents[k][2],
                            __builtin_fmaf(p[1], cents[k][1],
                                           p[0] * cents[k][0]));
                        float dd = (float)pts2[i] + cents2[k] - 2.0f * dot;
                        if (dd < bestd) {
                            bestd = dd;
                            bestk = k;
                        }
                    }
                    lab[i] = bestk;
                }
                float wsum[16] = {0.0f};
                float sums[16][3] = {{0.0f}};
                for (int i = 0; i < U; i++) {
                    int k = lab[i];
                    float w = (float)counts[i];
                    const float *p = pal_rgb_f + uniq[i] * 3;
                    wsum[k] += w;
                    sums[k][0] += w * p[0];
                    sums[k][1] += w * p[1];
                    sums[k][2] += w * p[2];
                }
                for (int k = 0; k < K; k++) {
                    if (wsum[k] > 0.0f) {
                        cents[k][0] = sums[k][0] / wsum[k];
                        cents[k][1] = sums[k][1] / wsum[k];
                        cents[k][2] = sums[k][2] / wsum[k];
                    }
                }
            }
            uint8_t scols[16];
            for (int k = 0; k < K; k++) {
                float c0 = cents[k][0], c1 = cents[k][1], c2 = cents[k][2];
                float cent2 = c0 * c0 + c1 * c1 + c2 * c2;
                float bestd = FLT_MAX;
                int bestc = 0;
                for (int c = 0; c < 256; c++) {
                    const float *p = pal_rgb_f + c * 3;
                    float dot = __builtin_fmaf(
                        c2, p[2],
                        __builtin_fmaf(c1, p[1], c0 * p[0]));
                    float dd = cent2 + (float)pal2[c] - 2.0f * dot;
                    if (dd < bestd) {
                        bestd = dd;
                        bestc = c;
                    }
                }
                scols[k] = (uint8_t)bestc;
            }
            int64_t sdist = 0;
            for (int i = 0; i < U; i++) {
                int bestd = INT32_MAX;
                for (int k = 0; k < K; k++) {
                    int dv = pal_dist[(int)uniq[i] * 256 + scols[k]];
                    if (dv < bestd)
                        bestd = dv;
                }
                sdist += (int64_t)bestd * counts[i];
            }
            if ((double)sdist < dist) {
                memcpy(gcols, scols, (size_t)K);
                dist = (double)sdist;
            }
            memcpy(cols, gcols, (size_t)K);
            for (int i = 0; i < 64; i++) {
                int bestk = 0;
                int bestd = INT32_MAX;
                int row = (int)uniq[uid[i]] * 256;
                for (int k = 0; k < K; k++) {
                    int dv = pal_dist[row + cols[k]];
                    if (dv < bestd) {
                        bestd = dv;
                        bestk = k;
                    }
                }
                code[i] = (uint8_t)bestk;
            }
        } else {
            for (int k = 0; k < K; k++)
                cols[k] = (k < U) ? uniq[k] : uniq[U - 1];
            for (int i = 0; i < 64; i++)
                code[i] = uid[i];
            dist = 0.0;
        }
        int op, cost;
        if (K == 2) { op = OP_INTRA2; cost = 11; }
        else if (K == 4) { op = OP_INTRA4; cost = 21; }
        else if (K == 8) { op = OP_INTRA8; cost = 33; }
        else { op = OP_INTRA16; cost = 49; }
        FastCand *fc = &res->c[n++];
        int plen = 1 + K;
        fc->payload[0] = (uint8_t)op;
        memcpy(fc->payload + 1, cols, (size_t)K);
        plen += pack_codes(code, K, fc->payload + 1 + K);
        set_candidate(fc, cost, dist, op, plen, 1);
        for (int i = 0; i < 64; i++)
            fc->out[i] = cols[code[i]];
    }

    if (U > 16) {
        FastCand *fc = &res->c[n++];
        set_candidate(fc, 65, 0.0, OP_RAW, 65, 0);
        fc->payload[0] = OP_RAW;
        memcpy(fc->payload + 1, flat, 64);
    }
    res->n = n;
}

GW_API int gw_fastcandlist_size(void)
{
    return (int)sizeof(FastCandList);
}
