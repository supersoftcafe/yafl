# Changelog

## Unreleased

- A file that does not parse is analysed as far as it can be read: its other
  errors stay, and so do go to definition and find references, there and in the
  files that use it.

- Only the files edited since the last whole analysis are analysed as you
  type; the command **YAFL: Analyse the Whole Workspace** analyses every file
  again. An edit to a large workspace is answered in about a second.

- The extension carries YAFL's version, the one `yaflc --version` prints,
  from YAFL 0.1 on; the entries below are its own earlier numbering. The
  self-installing script installs it with `code --install-extension`.

- Tests in the Test Explorer: `[test]` functions are listed and run from the
  editor, the test binary rebuilt only when the program has changed.
  Setting `yafl.test.buildArguments`.

## 0.2.0

- A language client: `.yafl` documents are served by `yaflc --lsp`, which
  gives diagnostics, go to definition and find references. The compiler to
  run is the `yafl.server.path` setting.

## 0.1.0

- Initial release: TextMate grammar, language configuration, and snippets for
  YAFL. Replaces the old `yafl.tmbundle/` at the repository root; grammar
  reconciled with `compiler/parsing/tokenizer.py`.
