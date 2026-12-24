# Edit the documentation

Start with the [overview](https://github.com/skywatch-bsky/osprey-atproto/blob/main/docs/README.md) or choose a topic from [SUMMARY.md on GitHub](https://github.com/skywatch-bsky/osprey-atproto/blob/main/docs/SUMMARY.md). You can read the Markdown files directly on GitHub or in a local editor.

1. Edit the topic under `docs/`. For a new chapter, add a `.md` file and link to it from `docs/SUMMARY.md`. mdBook uses this file to build the table of contents.
2. Link to chapters and images with paths relative to the file you're editing. Keep the `.md` extension so links work on GitHub. For files outside `docs/` and for `docs/SUMMARY.md` itself, use a GitHub URL like the [repository README](https://github.com/skywatch-bsky/osprey-atproto/blob/main/README.md). GitHub Pages doesn't serve those files as chapters.
3. [Install mdBook](https://rust-lang.github.io/mdBook/guide/installation.html), then run `mdbook serve --open` from the repository root. The root `book.toml` uses `docs/` as the source and writes the site to `docs/_build/`. Check the navigation, links, and images in the preview and in the Markdown source.
4. Stop the preview with Ctrl+C and run `mdbook build` from the repository root. The Release Contract workflow builds the book on pull requests and pushes to `main`; the [Documentation Pages workflow](https://github.com/skywatch-bsky/osprey-atproto/blob/main/.github/workflows/docs-pages.yml) publishes it to GitHub Pages when a release is published or the workflow is dispatched manually. Commit the Markdown source, not the generated HTML.

If you found a problem with the documentation but would rather not fix it yourself, see [Getting help](support.md) for how to report it.
