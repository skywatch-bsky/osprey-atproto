# Contribute to these docs

This documentation site is built with [mdBook](https://rust-lang.github.io/mdBook/) and published to GitHub Pages. The `mdbook` workflow builds the book on every push to `main` and deploys it, so changes merged into `main` go live automatically (see [.github/workflows/mdbook.yml](https://github.com/skywatch-bsky/osprey-atproto/blob/main/.github/workflows/mdbook.yml)).

You can edit existing pages in the GitHub web UI, or use the **🖉 Suggest an edit** icon at the top of the docs site. The icon opens the edit page for the matching file in this repository, based on the `edit-url-template` set in `book.toml`. To create a new page, update `SUMMARY.md` as well. Once you are done with your changes, open a pull request for review.

To understand more about how mdBook works, read about the [anatomy of a book](https://rust-lang.github.io/mdBook/guide/creating.html#anatomy-of-a-book).

## Documentation guidelines

The [ROOST community documentation guidelines](https://roostorg.github.io/community/documentation.html) are a useful style reference. They come from the upstream community.

## Developing locally

You need Git and `mdbook`. Install `mdbook` with the [official installation instructions](https://rust-lang.github.io/mdBook/guide/installation.html). The `cargo install` route needs a Rust toolchain; prebuilt binaries are also available.

Clone this repository:

```shell
git clone https://github.com/skywatch-bsky/osprey-atproto.git
cd osprey-atproto
```

From the repository root, start the build with live reload:

```shell
mdbook serve
```

Then make your changes and preview them in your web browser (at [http://localhost:3000](http://localhost:3000) by default). Commit, push, and open a pull request like in any other git project.
