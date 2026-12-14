- See `host/references/frontend.md` for React and MUI examples.
  Import `house/theme` and wrap the page in `ThemeProvider` with `CssBaseline`.
  Use bare imports. For `@mui/icons-material`, only the names in `host/references/vendor.md` exist.
- Use ONE `.jsx` file. The loader compiles the entry named by `data-app`.
  Split helpers into plain `.js` modules. Studio serves `vendor/` alongside
  the app. Its files are absent from the workspace.
- Use relative URLs, stable element IDs and `SelectProps={{ native: true }}`
  for dropdowns. In `test_app` use `type` and `select` so React sees changes.
  Render user content through JSX.
