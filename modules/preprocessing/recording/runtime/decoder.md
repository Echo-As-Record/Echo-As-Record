---
audience: human
doc-type: reference
based-on: build_decoder.py, recording decoder FD transport
---

# Recording release: private Linux decoder

Run on the **release builder**, not on account activation or on the end user's machine:

```sh
python3 modules/preprocessing/recording/runtime/build_decoder.py --output /var/tmp/recording-decoder
```

Python 3.12+, GNU make, GCC, binutils (including `readelf`), standard shell/build utilities in the system path and writable `/var/tmp` are build requirements. Provide a new or empty output directory. The build uses at most two make jobs. No root, system package installation, preinstalled FFmpeg, NASM, CUDA, network service, or separately provisioned musl toolchain is needed. Only the build downloads anything. For a disconnected rebuild add `--sources /path/to/share/source`.

Distribute the **entire** output directory with the module. Bind the private `bin/ffmpeg` and `bin/ffprobe` to [FFmpegDecoder](../src/ear_adapter/recognition_decode.py); never search the end user's `PATH`. Build natively on Linux x86-64 or little-endian ARM64 (`aarch64`); both tools are static, CPU-only ELF64 executables for the builder’s architecture. The ARM64 build targets the generic CPU rather than tuning for the build host. The builder rejects foreign or dynamically linked binaries before executing them: seekable `fd:` and `pipe:` are their only protocols. They accept MOV/M4A AAC-LC or ALAC and PCM16 WAV for EAR's use and can produce normalized PCM. EAR still owns input validation, codec restrictions, execution isolation, duration and resource limits. Disabling network protocols is not an OS sandbox. No model or recognizer is part of this decoder component.

The builder verifies unmodified release archives from [FFmpeg](https://ffmpeg.org/releases/) and [musl](https://musl.libc.org/releases/), before unpacking. The FFmpeg 7.1.6 pin was obtained after verifying its [upstream release signature](https://ffmpeg.org/releases/ffmpeg-7.1.6.tar.xz.asc) with release key `FCF986EA15E6E293A5644F10B4322F04D67658D8`. The musl 1.2.6 pin matches [Buildroot's published hash](https://github.com/buildroot/buildroot/blob/9b76ed99652caefc9ec97503772a2a99908a3f80/package/musl/musl.hash). Do not blindly change the FFmpeg major version: 9.1 emits final AAC packet discard-padding metadata rejected by EAR's current strict timeline validator. `share/source` contains both archives, their digests and the exact rebuild script; `share/licenses` contains upstream notices. Neither GPL/nonfree optional FFmpeg components nor the fixture encoder are part of the delivered bundle. Review upstream security fixes and rebuild both tools when updating pins.

## Offline acceptance

```sh
EAR_TEST_DECODER_BUNDLE=/var/tmp/recording-decoder \
EAR_TEST_AUDIO_ENCODER=/absolute/path/to/full/test-only/ffmpeg \
python -m pytest -q modules/preprocessing/recording/tests/test_bundled_decoder.py
```

The optional encoder is solely for generating a synthetic one-second tone during release acceptance; it is not needed for the normal test suite, bundle build, or runtime. These tests use EAR's actual descriptor-based decoder with AAC/ALAC M4A, and also exercise both binaries directly with PCM WAV. They check static linkage, the restricted protocol list, source digests and notices; they do not establish that a recognizer or deployment is ready.

For a restricted release, also run `test_restricted_aac_through_live_broker` in the same test file as the service UID/GID against a disposable running broker. Set `EAR_TEST_RESTRICTED_DECODER` to the absolute `runtimes/recording_upload/isolated` directory and `EAR_TEST_AUDIO_ENCODER` to the absolute test encoder. This exercises the actual confined musl tools on synthetic short and 30-minute AAC, including PCM length checks. Version probes alone do not start FFmpeg's output threads. The restricted filter permits musl's additional `CLONE_DETACHED` flag only for decoder tools, not for the glibc model workers.
