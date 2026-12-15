import { useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import { Alert, Button, CssBaseline, Stack, ThemeProvider, Typography } from "@mui/material";
import theme from "house/theme";

function Counter() {
  const [data, setData] = useState(null);
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState("");

  async function refresh() {
    setBusy(true);
    setError("");
    try {
      const response = await fetch("api/counter", { cache: "no-store" });
      if (!response.ok) throw new Error("Could not load the counter.");
      setData(await response.json());
    } catch (e) {
      setError(e.message);
    } finally {
      setBusy(false);
    }
  }

  useEffect(() => { refresh(); }, []);

  return <Stack spacing={2} sx={{ maxWidth: 480, mx: "auto", p: 4 }}>
    <Typography component="h1" variant="h5">Scheduled ticks</Typography>
    {error && <Alert severity="error">{error}</Alert>}
    {data && <>
      <Typography id="count" variant="h2" aria-live="polite">{data.value}</Typography>
      <Typography color="text.secondary">
        {data.last_due ? "Last due " + data.last_due : "Waiting for the first tick"}
      </Typography>
    </>}
    <Button id="refresh" variant="outlined" disabled={busy} onClick={refresh}>
      {busy ? "Loading…" : "Refresh"}
    </Button>
  </Stack>;
}

createRoot(document.getElementById("root")).render(
  <ThemeProvider theme={theme}><CssBaseline /><Counter /></ThemeProvider>
);
