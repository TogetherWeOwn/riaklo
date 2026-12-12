# Development

## First checkout

Run `bash scripts/setup-worktree.sh` through the T3 setup action, or `cargo fetch --locked`, `npm ci` at the root and `npm ci --prefix workers/api --ignore-scripts`.

CI runs `cargo fmt`, `cargo clippy`, `cargo check` and `cargo test` for Rust, `npm run check` and `npm run build` for the web shell, and the Worker sign-in harness in `workers/api/` (`npm run test:auth`, `npm run test:signin-matrix`), which needs `worker-build` 0.9.0 and Playwright Chromium.
