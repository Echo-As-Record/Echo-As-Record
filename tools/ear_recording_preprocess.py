"""Compatibility entry point for the packaged, scoped ear-native-worker."""

from ear_adapter.native_worker_cli import main

if __name__ == "__main__":
    raise SystemExit(main())
