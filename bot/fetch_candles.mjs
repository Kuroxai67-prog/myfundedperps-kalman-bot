import WebSocket from "ws";

const url = "wss://api-stream.myfundedperpetuals.com/v1/market-data";
const apiKey = process.env.MFP_API_KEY ?? "";
const requestId = 1;
let finished = false;

if (!apiKey.startsWith("fp_test_")) {
  console.error("Market data requires the sandbox API key in MFP_API_KEY.");
  process.exit(1);
}

const socket = new WebSocket(url, {
  headers: { Authorization: `Bearer ${apiKey}` },
});

function fail(message) {
  if (finished) return;
  finished = true;
  clearTimeout(timer);
  console.error(message);
  socket.close();
  process.exitCode = 1;
}

const timer = setTimeout(() => fail("Market-data request timed out."), 25000);

socket.on("open", () => {
  socket.send(JSON.stringify({
    op: "req",
    id: requestId,
    method: "candles.history",
    payload: {
      provider: "binance",
      symbol: "BTCUSDT",
      interval: "5m",
      limit: 1500,
    },
  }));
});

socket.on("message", (data) => {
  let frame;
  try {
    frame = JSON.parse(String(data));
  } catch {
    fail("Market-data response was not valid JSON.");
    return;
  }

  if (frame.id !== requestId) return;
  if (frame.op === "err") {
    const reason = frame.error?.message;
    fail(typeof reason === "string" ? reason : "Market-data request was rejected.");
    return;
  }
  if (frame.op !== "res") return;
  if (!Array.isArray(frame.result)) {
    fail("Market-data response did not contain a candle list.");
    return;
  }

  finished = true;
  clearTimeout(timer);
  process.stdout.write(JSON.stringify(frame.result));
  socket.close();
});

socket.on("unexpected-response", (_request, response) => {
  fail(`Market-data WebSocket upgrade refused with HTTP ${response.statusCode}.`);
});
socket.on("error", (error) => {
  fail(`Market-data WebSocket connection failed: ${error.message}`);
});
socket.on("close", (code, reason) => {
  if (!finished) {
    const detail = reason.toString();
    fail(`Market-data WebSocket closed before returning candles (code ${code}${detail ? `, ${detail}` : ""}).`);
  }
});
