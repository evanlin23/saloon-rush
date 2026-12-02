/* Saloon Rush search core in C: a port of the large-neighbourhood search in
 * solver2.py (same moves, same objective, same annealing schedule), for speed.
 *
 * Usage: lns data.txt out.txt seed seconds t0 t1 [--check]
 *
 * data.txt is written by solver2.py (--engine c): problem size, drivers, one
 * travel-minute matrix per class over the "key" nodes, orders, the per-delivery
 * objective table indexed by lateness, and an optional warm-start solution.
 * out.txt receives the best solution found: "objective travel iterations", then
 * one line per driver: "<len> <event> <event> ...". It is rewritten whenever the
 * best improves (at most every 10 s) and at the end.
 *
 * Events are ints: e = 2*order + kind (0 pickup, 1 dropoff), as in solver2.py.
 * --check verifies every insertion's predicted gain against a full rebuild.
 */
#include <math.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#define MAXN 600
#define MAXL (2 * MAXN)
#define MAXD 32
#define MAXC 8

static int N, ND, K, END_T, NC;
static int cap[MAXD], start_node[MAXD], dcls[MAXD];
static int *mat[MAXC];
static int enode[2 * MAXN], ready[2 * MAXN], dl[2 * MAXN];
static int ord_ready[MAXN], ord_deadline[MAXN];
static double *TABLE;
static int OFF, TLEN;
static double rel[MAXN][MAXN];
static int CHECK = 0;
static long check_inserts = 0, check_bad = 0;

typedef struct {
    int len;
    int seq[MAXL];
    int T[MAXL + 1], Nd[MAXL + 1], LD[MAXL + 1], TR[MAXL + 1];
    double SC[MAXL + 1];
} Route;

static Route R[MAXD];
static int where_[MAXN];

/* ---------- random numbers (xorshift64*) ---------- */
static uint64_t rng_state;
static uint64_t rng_next(void) {
    rng_state ^= rng_state >> 12;
    rng_state ^= rng_state << 25;
    rng_state ^= rng_state >> 27;
    return rng_state * 2685821657736338717ULL;
}
static double rnd(void) { return (rng_next() >> 11) * (1.0 / 9007199254740992.0); }
static int randint(int a, int b) { return a + (int)(rnd() * (b - a + 1)); } /* inclusive */

static double now_s(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return ts.tv_sec + ts.tv_nsec * 1e-9;
}

static inline double pts(int late) {
    int i = late + OFF;
    if (i < 0) i = 0;
    if (i >= TLEN) i = TLEN - 1;
    return TABLE[i];
}

/* ---------- routes ---------- */
static int rebuild(Route *r, int d) {
    const int *M = mat[dcls[d]];
    int t = 0, node = start_node[d], load = 0, tr = 0, ok = 1;
    double sc = 0;
    r->T[0] = 0; r->Nd[0] = node; r->LD[0] = 0; r->TR[0] = 0; r->SC[0] = 0;
    for (int j = 0; j < r->len; j++) {
        int e = r->seq[j], nn = enode[e], dd = M[node * K + nn];
        t += dd; tr += dd; node = nn;
        if (e & 1) {
            load--;
            sc += pts(t - dl[e]);
        } else {
            if (t < ready[e]) t = ready[e];
            load++;
            if (load > cap[d]) ok = 0;
        }
        if (t > END_T) ok = 0;
        r->T[j + 1] = t; r->Nd[j + 1] = node; r->LD[j + 1] = load;
        r->TR[j + 1] = tr; r->SC[j + 1] = sc;
    }
    return ok;
}

/* Best place for order i in route r: pickup before seq[a], dropoff before seq[b]. */
static int best_insert(const Route *r, int d, int i, double *bk, double *bds, int *bdt,
                       int *ba, int *bb) {
    const int *M = mat[dcls[d]];
    int L = r->len, cp = cap[d];
    int P = 2 * i, pn = enode[P], qn = enode[P + 1], rp = ready[P], dq = dl[P + 1];
    double base_sc = r->SC[L];
    int base_tr = r->TR[L];
    int found = 0;
    double best = 0;
    for (int a = 0; a <= L; a++) {
        if (r->LD[a] + 1 > cp) continue;
        int d0 = M[r->Nd[a] * K + pn];
        int t = r->T[a] + d0;
        if (t < rp) t = rp;
        if (t > END_T) continue;
        int tr = r->TR[a] + d0, node = pn, load = r->LD[a] + 1;
        double sc = r->SC[a];
        int b = a;
        for (;;) {
            int d2 = M[node * K + qn];
            int t2 = t + d2;
            if (t2 <= END_T) {
                int tr2 = tr + d2, n2 = qn, j = b, ok = 1;
                double sc2 = sc + pts(t2 - dq);
                while (j < L) {
                    int e = r->seq[j], nn = enode[e], dd = M[n2 * K + nn];
                    t2 += dd; tr2 += dd; n2 = nn;
                    if (e & 1)
                        sc2 += pts(t2 - dl[e]);
                    else if (t2 < ready[e])
                        t2 = ready[e];
                    if (t2 > END_T) { ok = 0; break; }
                    j++;
                    if (t2 == r->T[j]) { /* back in step with the old route */
                        sc2 += r->SC[L] - r->SC[j];
                        tr2 += r->TR[L] - r->TR[j];
                        break;
                    }
                }
                if (ok) {
                    double ds = sc2 - base_sc;
                    int dt = tr2 - base_tr;
                    double k = ds * 10000.0 - dt;
                    if (!found || k > best) {
                        found = 1; best = k; *bds = ds; *bdt = dt; *ba = a; *bb = b;
                    }
                }
            }
            if (b == L) break;
            int e = r->seq[b], nn = enode[e], dd = M[node * K + nn];
            t += dd; tr += dd; node = nn;
            if (e & 1) {
                load--;
                sc += pts(t - dl[e]);
            } else {
                if (t < ready[e]) t = ready[e];
                load++;
                if (load > cp) break;
            }
            if (t > END_T) break;
            b++;
        }
    }
    if (found) *bk = best;
    return found;
}

static void route_insert(Route *r, int d, int i, int a, int b) {
    static int tmp[MAXL];
    int L = r->len, n = 0;
    for (int j = 0; j < a; j++) tmp[n++] = r->seq[j];
    tmp[n++] = 2 * i;
    for (int j = a; j < b; j++) tmp[n++] = r->seq[j];
    tmp[n++] = 2 * i + 1;
    for (int j = b; j < L; j++) tmp[n++] = r->seq[j];
    memcpy(r->seq, tmp, n * sizeof(int));
    r->len = n;
    rebuild(r, d);
}

static void remove_orders(const int *drop, int nd) {
    static char gone[MAXN];
    static char touched[MAXD];
    memset(touched, 0, sizeof(touched));
    for (int k = 0; k < nd; k++) {
        gone[drop[k]] = 1;
        touched[where_[drop[k]]] = 1;
        where_[drop[k]] = -1;
    }
    for (int d = 0; d < ND; d++) {
        if (!touched[d]) continue;
        Route *r = &R[d];
        int n = 0;
        for (int j = 0; j < r->len; j++)
            if (!gone[r->seq[j] >> 1]) r->seq[n++] = r->seq[j];
        r->len = n;
        rebuild(r, d);
    }
    for (int k = 0; k < nd; k++) gone[drop[k]] = 0;
}

static int try_insert(int i, double noise) {
    int found = 0, bd = -1, bdt = 0, ba = 0, bb = 0;
    double bestk = 0, bds = 0;
    for (int d = 0; d < ND; d++) {
        double k, ds;
        int dt, a, b;
        if (best_insert(&R[d], d, i, &k, &ds, &dt, &a, &b)) {
            double kk = k + (noise > 0 ? rnd() * noise * 10000.0 : 0);
            if (!found || kk > bestk) {
                found = 1; bestk = kk; bd = d; bds = ds; bdt = dt; ba = a; bb = b;
            }
        }
    }
    if (!found || bds * 10000.0 - bdt <= 0) return 0;
    double old_sc = R[bd].SC[R[bd].len];
    int old_tr = R[bd].TR[R[bd].len];
    route_insert(&R[bd], bd, i, ba, bb);
    where_[i] = bd;
    if (CHECK) {
        check_inserts++;
        int ok = rebuild(&R[bd], bd);
        double ds = R[bd].SC[R[bd].len] - old_sc;
        int dt = R[bd].TR[R[bd].len] - old_tr;
        if (!ok || fabs(ds - bds) > 1e-6 || dt != bdt) {
            if (check_bad < 5)
                fprintf(stderr, "CHECK mismatch: order %d driver %d predicted (%.2f,%d) "
                                "actual (%.2f,%d) feasible=%d\n", i, bd, bds, bdt, ds, dt, ok);
            check_bad++;
        }
    }
    return 1;
}

static void total(double *sc, int *tr) {
    double s = 0;
    int t = 0;
    for (int d = 0; d < ND; d++) { s += R[d].SC[R[d].len]; t += R[d].TR[R[d].len]; }
    *sc = s; *tr = t;
}
static double key_of(void) { double s; int t; total(&s, &t); return s * 10000.0 - t; }

/* ---------- snapshots (sequences only; rebuild on restore) ---------- */
typedef struct {
    int len[MAXD];
    int seq[MAXD][MAXL];
    int where[MAXN];
} Snap;

static void snap_take(Snap *s) {
    for (int d = 0; d < ND; d++) {
        s->len[d] = R[d].len;
        memcpy(s->seq[d], R[d].seq, R[d].len * sizeof(int));
    }
    memcpy(s->where, where_, N * sizeof(int));
}
static void snap_restore(const Snap *s) {
    for (int d = 0; d < ND; d++) {
        if (R[d].len == s->len[d] && !memcmp(R[d].seq, s->seq[d], s->len[d] * sizeof(int)))
            continue;
        R[d].len = s->len[d];
        memcpy(R[d].seq, s->seq[d], s->len[d] * sizeof(int));
        rebuild(&R[d], d);
    }
    memcpy(where_, s->where, N * sizeof(int));
}

/* ---------- helpers ---------- */
static void shuffle(int *a, int n) {
    for (int i = n - 1; i > 0; i--) {
        int j = randint(0, i), t = a[i];
        a[i] = a[j]; a[j] = t;
    }
}
static double *sort_key;
static int cmp_key(const void *x, const void *y) {
    double a = sort_key[*(const int *)x], b = sort_key[*(const int *)y];
    return (a > b) - (a < b);
}
static void sort_by(int *a, int n, double *keybuf) {
    sort_key = keybuf;
    qsort(a, n, sizeof(int), cmp_key);
}

static void write_best(const char *path, const Snap *s, double obj, int tr, long it) {
    char tmp[4096];
    snprintf(tmp, sizeof(tmp), "%s.tmp", path);
    FILE *f = fopen(tmp, "w");
    if (!f) { perror("write"); return; }
    fprintf(f, "%.6f %d %ld\n", obj, tr, it);
    for (int d = 0; d < ND; d++) {
        fprintf(f, "%d", s->len[d]);
        for (int j = 0; j < s->len[d]; j++) fprintf(f, " %d", s->seq[d][j]);
        fprintf(f, "\n");
    }
    fclose(f);
    rename(tmp, path);
}

static int read_int(FILE *f) {
    int x;
    if (fscanf(f, "%d", &x) != 1) { fprintf(stderr, "bad data file\n"); exit(2); }
    return x;
}

int main(int argc, char **argv) {
    if (argc < 7) {
        fprintf(stderr, "usage: lns data.txt out.txt seed seconds t0 t1 [--check]\n");
        return 2;
    }
    const char *out = argv[2];
    uint64_t seed = strtoull(argv[3], NULL, 10);
    double seconds = atof(argv[4]), t0 = atof(argv[5]), t1 = atof(argv[6]);
    if (argc > 7 && !strcmp(argv[7], "--check")) CHECK = 1;
    rng_state = seed * 0x9E3779B97F4A7C15ULL + 0x2545F4914F6CDD1DULL;
    if (!rng_state) rng_state = 1;
    for (int i = 0; i < 10; i++) rng_next();

    FILE *f = fopen(argv[1], "r");
    if (!f) { perror("data"); return 2; }
    N = read_int(f); ND = read_int(f); K = read_int(f); END_T = read_int(f); NC = read_int(f);
    if (N > MAXN || ND > MAXD || NC > MAXC) { fprintf(stderr, "instance too large\n"); return 2; }
    for (int d = 0; d < ND; d++) { cap[d] = read_int(f); start_node[d] = read_int(f); dcls[d] = read_int(f); }
    for (int c = 0; c < NC; c++) {
        mat[c] = malloc(sizeof(int) * K * K);
        for (int x = 0; x < K * K; x++) mat[c][x] = read_int(f);
    }
    for (int i = 0; i < N; i++) {
        enode[2 * i] = read_int(f); enode[2 * i + 1] = read_int(f);
        ord_ready[i] = read_int(f); ord_deadline[i] = read_int(f);
        ready[2 * i] = ord_ready[i]; ready[2 * i + 1] = 0;
        dl[2 * i] = 0; dl[2 * i + 1] = ord_deadline[i];
    }
    OFF = read_int(f); TLEN = read_int(f);
    TABLE = malloc(sizeof(double) * TLEN);
    for (int x = 0; x < TLEN; x++)
        if (fscanf(f, "%lf", &TABLE[x]) != 1) { fprintf(stderr, "bad table\n"); return 2; }
    int has_init = read_int(f);
    for (int i = 0; i < N; i++) where_[i] = -1;
    for (int d = 0; d < ND; d++) {
        R[d].len = 0;
        if (has_init) {
            R[d].len = read_int(f);
            for (int j = 0; j < R[d].len; j++) {
                R[d].seq[j] = read_int(f);
                where_[R[d].seq[j] >> 1] = d;
            }
        }
        if (!rebuild(&R[d], d)) { fprintf(stderr, "warm start infeasible on driver %d\n", d); return 2; }
    }
    fclose(f);

    /* relatedness, as in solver2.py: driver 0's class matrix + ready-time gap */
    const int *M0 = mat[dcls[0]];
    for (int i = 0; i < N; i++)
        for (int j = 0; j < N; j++)
            rel[i][j] = M0[enode[2 * i] * K + enode[2 * j]] + M0[enode[2 * i + 1] * K + enode[2 * j + 1]]
                        + 0.5 * abs(ord_ready[i] - ord_ready[j]);

    static int idx[MAXN];
    static double kb[MAXN];
    if (!has_init) { /* greedy construction: by deadline with jitter */
        for (int i = 0; i < N; i++) { idx[i] = i; kb[i] = ord_deadline[i] + rnd() * 20; }
        sort_by(idx, N, kb);
        for (int i = 0; i < N; i++) try_insert(idx[i], 0);
    }

    static Snap snap, best_snap;
    double cur = key_of(), best = cur;
    snap_take(&best_snap);
    double t_start = now_s(), last_write = t_start;
    long it = 0;
    static int assigned[MAXN], unassigned[MAXN], drop[MAXN], cands[2 * MAXN], mine[MAXN];
    static double ck[MAXN];

    for (;;) {
        double el = now_s() - t_start;
        if (el > seconds) break;
        double T = t0 * pow(t1 / t0, el / seconds);
        it++;
        snap_take(&snap);
        int na = 0, nu = 0;
        for (int i = 0; i < N; i++) {
            if (where_[i] >= 0) assigned[na++] = i;
            else unassigned[nu++] = i;
        }
        int k = randint(3, 12), nd = 0;
        double m = rnd();
        if (m < 0.4 && na > 0) {
            int s = assigned[randint(0, na - 1)];
            for (int x = 0; x < na; x++) kb[assigned[x]] = rel[s][assigned[x]] + rnd() * 6;
            sort_by(assigned, na, kb);
            nd = k < na ? k : na;
            memcpy(drop, assigned, nd * sizeof(int));
        } else if (m < 0.6) {
            int d = randint(0, ND - 1), nm = 0;
            for (int x = 0; x < na; x++) if (where_[assigned[x]] == d) mine[nm++] = assigned[x];
            shuffle(mine, nm);
            nd = k < nm ? k : nm;
            memcpy(drop, mine, nd * sizeof(int));
        } else {
            shuffle(assigned, na);
            nd = k < na ? k : na;
            memcpy(drop, assigned, nd * sizeof(int));
        }
        remove_orders(drop, nd);

        int nc = 0;
        for (int x = 0; x < nd; x++) cands[nc++] = drop[x];
        int extra = randint(0, 2 * k);
        if (extra > nu) extra = nu;
        shuffle(unassigned, nu);
        for (int x = 0; x < extra; x++) cands[nc++] = unassigned[x];
        shuffle(cands, nc);
        double r = rnd();
        if (r < 0.5) { /* deadline or ready order; random tie-break keeps the shuffle's role */
            for (int x = 0; x < nc; x++)
                ck[cands[x]] = (r < 0.3 ? ord_deadline[cands[x]] : ord_ready[cands[x]]) + rnd() * 1e-3;
            sort_by(cands, nc, ck);
        }
        double noise = rnd() < 0.3 ? 3.0 : 0.0;
        for (int x = 0; x < nc; x++) try_insert(cands[x], noise);

        double nw = key_of();
        double delta = (nw - cur) / 10000.0;
        if (delta >= 0 || rnd() < exp(delta / T)) {
            cur = nw;
            if (cur > best) {
                best = cur;
                snap_take(&best_snap);
                if (now_s() - last_write > 10) {
                    double s; int tr; total(&s, &tr);
                    write_best(out, &best_snap, s, tr, it);
                    last_write = now_s();
                }
            }
        } else {
            snap_restore(&snap);
        }
    }
    snap_restore(&best_snap);
    double s; int tr;
    total(&s, &tr);
    write_best(out, &best_snap, s, tr, it);
    if (CHECK)
        fprintf(stderr, "check: %ld insertions verified, %ld mismatches\n", check_inserts, check_bad);
    return 0;
}
