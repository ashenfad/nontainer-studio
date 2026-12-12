import { useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import { Alert, Button, CssBaseline, Stack, TextField, ThemeProvider, Typography } from "@mui/material";
import theme from "house/theme";

function Reminders() {
  const [rows, setRows] = useState([]);
  const [form, setForm] = useState({ id: 1, note: "", due: "" });
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(true);

  async function request(method, data) {
    setBusy(true);
    setError("");
    try {
      const response = await fetch("api/reminders", {
        method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(data),
      });
      const body = await response.json();
      if (!response.ok) throw new Error(body.error || response.statusText);
      setRows(body);
    } catch (e) {
      setError(e.message);
    } finally {
      setBusy(false);
    }
  }

  useEffect(() => { request("GET"); }, []);

  return <Stack spacing={2} sx={{ maxWidth: 540, mx: "auto", p: 3 }}>
    <Typography variant="h5">Shared reminders</Typography>
    <TextField id="slot" label="Slot (1–100)" type="number" value={form.id}
      onChange={e => setForm({ ...form, id: e.target.value })} />
    <TextField id="note" label="Note" value={form.note}
      onChange={e => setForm({ ...form, note: e.target.value })} />
    <TextField id="due" label="Due time with offset" placeholder="2030-01-02T09:00Z" value={form.due}
      onChange={e => setForm({ ...form, due: e.target.value })} />
    <Button id="save" disabled={busy} variant="contained"
      onClick={() => request("POST", { ...form, id: Number(form.id) })}>Save in slot</Button>
    <Button id="refresh" disabled={busy} onClick={() => request("GET")}>Refresh</Button>
    {error && <Alert severity="error">{error}</Alert>}
    {rows.map(row => <Stack key={row.id} data-key={row.id}>
      <Typography>{row.id}. {row.note} · {row.due} · {row.ready ? "Due" : "Waiting"}</Typography>
      <Button id={"edit-" + row.id} onClick={() => setForm(row)}>Edit</Button>
      <Button id={"cancel-" + row.id} disabled={busy}
        onClick={() => request("DELETE", { id: row.id })}>Cancel</Button>
    </Stack>)}
  </Stack>;
}

createRoot(document.getElementById("root")).render(
  <ThemeProvider theme={theme}><CssBaseline /><Reminders /></ThemeProvider>
);
