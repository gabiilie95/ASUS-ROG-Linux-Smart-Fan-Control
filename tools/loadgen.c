// usage: loadgen cpu|mem <threads> <seconds> [duty] [period_ms]
//   cpu: arithmetic that stays inside the core (no memory traffic)
//   mem: copies 128 MB buffers back and forth (maximum memory-bus traffic)
//   duty (0-1, cpu only): each thread works duty*period_ms (default 2000), then sleeps the rest,
//   from its own random phase, like light desktop work. Absent or 1: steady load.
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
static volatile int stop; static const char *mode; static double duty = 1, period = 2;
static double now(void) { struct timespec t; clock_gettime(CLOCK_MONOTONIC, &t); return t.tv_sec + t.tv_nsec / 1e9; }
static void nap(double s) {     // in short slices, so a stop is seen within 50 ms
    for (double end = now() + s, left; !stop && (left = end - now()) > 0; ) {
        if (left > 0.05) left = 0.05;
        struct timespec t = { (time_t)left, (long)((left - (time_t)left) * 1e9) }; nanosleep(&t, 0);
    }
}
static void *w(void *a) {
    if (mode[0] == 'c') {
        unsigned long y = 88172645463325252UL; volatile unsigned long sink = 0;
        unsigned seed = (unsigned)(size_t)a * 2654435761u + (unsigned)time(0);
        if (duty < 1) nap(period * (rand_r(&seed) / (RAND_MAX + 1.0)));
        while (!stop) {
            for (double end = now() + duty * period; !stop && (duty >= 1 || now() < end); ) {
                for (int i = 0; i < 1000000; i++) { y ^= y << 13; y ^= y >> 7; y ^= y << 17; }
                sink += y;
            }
            if (duty < 1) nap((1 - duty) * period);
        }
        (void)sink;
    } else {
        size_t n = 128UL << 20; char *s = malloc(n), *d = malloc(n);
        if (!s || !d) return 0;
        memset(s, 1, n); memset(d, 2, n);
        while (!stop) { memcpy(d, s, n); memcpy(s, d, n); }
        free(s); free(d);
    }
    return 0;
}
int main(int argc, char **argv) {
    mode = argc > 1 ? argv[1] : "cpu"; int nt = argc > 2 ? atoi(argv[2]) : 4; double secs = argc > 3 ? atof(argv[3]) : 5;
    if (argc > 4) duty = atof(argv[4]);
    if (argc > 5) period = atof(argv[5]) / 1000;
    if (!(duty > 0 && duty <= 1) || !(period >= 0.01 && period <= 3600)) {
        fprintf(stderr, "duty must be above 0 and at most 1, period_ms 10 to 3600000\n"); return 2;
    }
    pthread_t t[64]; if (nt > 64) nt = 64;
    for (int i = 0; i < nt; i++) pthread_create(&t[i], 0, w, (void *)(size_t)(i + 1));
    struct timespec ts = { (time_t)secs, 0 }; nanosleep(&ts, 0);
    stop = 1; for (int i = 0; i < nt; i++) pthread_join(t[i], 0);
    return 0;
}
