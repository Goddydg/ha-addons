/*
 * Klangregelung für den Küchen-Ton: zwei Kuhschwanz-Filter (Bass + Höhen) und Balance auf S16_LE Stereo.
 * Wird von raop_sender.py per ctypes aufgerufen; arbeitet direkt im übergebenen Puffer.
 *
 * c:   2 Filter x 5 Koeffizienten (b0, b1, b2, a1, a2), bereits durch a0 geteilt
 * s:   Filterzustand, 2 Kanäle x 2 Filter x 2 Werte (bleibt zwischen den Aufrufen erhalten)
 * pre: Vorabsenkung, damit eine Anhebung nicht übersteuert
 * gl, gr: Balance – Faktor für links/rechts (1.0 = unverändert, nie über 1.0)
 * tauschen: 1 = linken und rechten Kanal am Ausgang tauschen (Boxen vertauscht angeschlossen);
 *           gl/gr gelten dann für die Box, auf der der Kanal tatsächlich ankommt
 */
#include <stdint.h>
#include <math.h>

/* weicher Begrenzer: bis 75 % unverändert, darüber sanft gegen Vollaussteuerung */
static double soft(double x)
{
    const double t = 24576.0, l = 32767.0;
    double a = x < 0 ? -x : x;
    if (a <= t) return x;
    a = t + (l - t) * tanh((a - t) / (l - t));
    return x < 0 ? -a : a;
}

void klang_process(int16_t *buf, int frames, const double *c, double *s, double pre,
                   double gl, double gr, int tauschen)
{
    for (int i = 0; i < frames; i++) {
        for (int ch = 0; ch < 2; ch++) {
            double x = buf[2 * i + ch] * pre * (ch == 0 ? gl : gr);
            for (int k = 0; k < 2; k++) {
                const double *q = c + 5 * k;
                double *z = s + 4 * ch + 2 * k;
                double y = q[0] * x + z[0];
                z[0] = q[1] * x - q[3] * y + z[1];
                z[1] = q[2] * x - q[4] * y;
                x = y;
            }
            x = soft(x);
            if (x > 32767.0) x = 32767.0;
            if (x < -32768.0) x = -32768.0;
            buf[2 * i + ch] = (int16_t)(x >= 0 ? x + 0.5 : x - 0.5);
        }
        if (tauschen) {
            int16_t t = buf[2 * i];
            buf[2 * i] = buf[2 * i + 1];
            buf[2 * i + 1] = t;
        }
    }
}
