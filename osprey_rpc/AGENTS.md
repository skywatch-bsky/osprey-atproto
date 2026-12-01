# Generated Python RPC Bindings

Last verified: 2026-11-15

## Source-of-truth contract
Every file matching `*_pb2*.py` is GENERATED from repository-root `proto/` sources. Never hand-edit generated files: fixes there disappear on regeneration and can desynchronize Python and Rust wire contracts.

Edit the relevant `.proto` source, then run `./gen-protos.sh` from the repository root. The script invokes `uv run -m grpc_tools.protoc` for `proto/osprey/**/*.proto` and writes protobuf and gRPC Python bindings into `osprey_rpc/src/`.

The coordinator's `build.rs` consumes the same root proto sources for Rust bindings; consider both consumers when changing messages or services. Review generated changes alongside their source changes.
