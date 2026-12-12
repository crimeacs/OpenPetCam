# OpenPetCam watcher CPU experiments

This adapts [Karpathy's autoresearch loop](https://github.com/karpathy/autoresearch/blob/228791fb499afffb54b46200aca536f79142f117/program.md)
to a fixed amount of camera work. Run locally with trusted commits only. The runner executes Python from both
commits. Keep recordings, models, receipts and results under the ignored `eval/` directory.

## Set up

Start a fresh research branch at a reviewed release. Freeze this file and `prepare.py` before proposing changes.
The default input is locally held 640×360 search JPEGs, one directory per session. Supply at least five sessions
and at least 12 frames per split. Every fourth session is reserved for confirmation. Do not train on these data.
Use the same laptop, interpreter and library versions across a run. Avoid other CPU workloads.

```sh
mkdir -p eval/cpu-run
python3 tools/autoresearch/prepare.py --base v0.5.1 --candidate v0.5.1 --output eval/cpu-run/control.json
```

## Loop

1. Record the control, input hash and evaluator hash. Use a private TSV with columns `commit`, `cpu_ms`,
   `rss_mib`, `status` and `description`. Keep the JSON receipts for all trials.
2. Change **only** `server/watch.py` in a candidate commit. Preserve the stream, timing, frame selection, motion
   thresholds, privacy, model weights and input tensors. Do not introduce dependencies or recognize the benchmark.
3. Compare the candidate with the last accepted commit, with a fresh output path and a 90-second timeout.
   Both processes warm up before 12 paired runs. The first process alternates. Each timed batch consumes 48 idle
   and 48 active frames and prepares 16 verifier crops. Wall time, transport, storage and actual inference are
   excluded from the CPU score. This mix measures frame preparation only, not whole-machine utilization.
4. Discard timing wins unless the entire replay has identical motion, image, JPEG and model input hashes.
   Require a median paired CPU improvement of at least 3%, wins in at least 80% of pairs, no stage regression
   above 5% and at most 12 MiB additional peak RSS. Also discard needless complexity. Record errors and timeouts
   as crashes. Keep a rejected experiment's hash in the log, restore the last accepted source, and try a new idea.
5. Freeze the winner. Run `--confirm` once against the original release on separate sessions, with at least
   300 seconds of paired measurement and a 600-second timeout. Reject the batch if confirmation fails. Check
   the real models separately using `tools/replay.py compare` and run `tools/run_tests.sh` before release.
   Check live service CPU by activity mode, audio, recording integrity, frame freshness and the host's credit
   balance separately. Trial results never trigger installation or publication.
