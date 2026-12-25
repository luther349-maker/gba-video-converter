#include <mgba/core/core.h>
#include <mgba/core/config.h>
#include <mgba/core/interface.h>
#include <mgba/core/log.h>
#include <mgba-util/vfs.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>

static int16_t* abuf = NULL;
static size_t alen = 0;   /* samples (not int16 count) */
static size_t acap = 0;

static void postFrame(struct mAVStream* s, int16_t l, int16_t r) {
    (void)s;
    if (alen + 2 <= acap) {
        abuf[alen++] = l;
        abuf[alen++] = r;
    }
}

int main(int argc, char** argv) {
    if (argc < 6) {
        fprintf(stderr, "usage: %s rom outprefix frames audio.raw shotframe...\n", argv[0]);
        return 2;
    }
    const char* rom = argv[1];
    const char* prefix = argv[2];
    int frames = atoi(argv[3]);
    const char* audioPath = argv[4];
    int shotN = argc - 5;
    int* shots = calloc(shotN ? shotN : 1, sizeof(int));
    for (int i = 0; i < shotN; i++) shots[i] = atoi(argv[5 + i]);

    acap = (size_t)frames * 620u * 2u;
    abuf = malloc(acap * sizeof(int16_t));
    if (!abuf) { fprintf(stderr, "oom\n"); return 1; }

    struct mCore* core = mCoreFind(rom);
    if (!core) { fprintf(stderr, "mCoreFind failed\n"); return 1; }
    core->init(core);
    mCoreInitConfig(core, "capture");
    struct mCoreOptions opts = {0};
    opts.skipBios = true;
    opts.useBios = false;
    opts.audioBuffers = 4096;
    opts.sampleRate = 32768;
    opts.mute = false; opts.volume = 0x100;
    mCoreConfigLoadDefaults(&core->config, &opts);
    mCoreConfigSetDefaultValue(&core->config, "idleOptimization", "remove");
    mCoreLoadConfig(core);

    struct mAVStream stream = {0};
    stream.postAudioFrame = postFrame;
    core->setAVStream(core, &stream);
    if (!mCoreLoadFile(core, rom)) { fprintf(stderr, "mCoreLoadFile failed\n"); return 1; }

    unsigned w = 0, h = 0;
    if (core->desiredVideoDimensions) core->desiredVideoDimensions(core, &w, &h);
    if (!w || !h) { w = 240; h = 160; }
    unsigned sw = w;
    color_t* vbuf = calloc((size_t)sw * h, sizeof(color_t));
    core->setVideoBuffer(core, vbuf, sw);
    core->reset(core);

    int si = 0;
    for (int f = 0; f < frames; f++) {
        core->runFrame(core);
        while (si < shotN && shots[si] == f) {
            char path[1024];
            snprintf(path, sizeof(path), "%s_%05d.raw", prefix, f);
            FILE* pf = fopen(path, "wb");
            if (pf) {
                fwrite(vbuf, sizeof(color_t), (size_t)sw * h, pf);
                fclose(pf);
            }
            si++;
        }
    }
    FILE* af = fopen(audioPath, "wb");
    if (af) {
        fwrite(abuf, sizeof(int16_t), alen, af);
        fclose(af);
    }
    fprintf(stderr, "frames=%d audioPairs=%zu audioSeconds=%.3f video=%ux%u\n",
            frames, alen / 2, (double)(alen / 2) / 32768.0, w, h);
    /* Optional telemetry: MGBA_WATCH=0xaddr:name,0xaddr:name */
    {
        const char* spec = getenv("MGBA_WATCH");
        if (spec && *spec) {
            char* copy = strdup(spec);
            char* save = NULL;
            char* tok = strtok_r(copy, ",", &save);
            while (tok) {
                char* colon = strchr(tok, ':');
                if (colon) {
                    *colon = 0;
                    unsigned long addr = strtoul(tok, NULL, 0);
                    fprintf(stderr, "WATCH %s=%u\n", colon + 1,
                            core->busRead32(core, (uint32_t)addr));
                }
                tok = strtok_r(NULL, ",", &save);
            }
            free(copy);
        }
    }
    free(abuf); free(vbuf); free(shots);
    core->unloadROM(core);
    mCoreConfigDeinit(&core->config);
    core->deinit(core);
    return 0;
}
