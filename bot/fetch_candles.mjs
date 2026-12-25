const url = "wss://api-stream.myfundedperpetuals.com/v1/market-data";
const requestId = 1;
let finished = false;
const socket = new WebSocket(url);

function fail(message) {
  if (finished) return;
  finished = true;
  clearTimeout(timer);
  console.error(message);
  socket.close();
  process.exitCode = 1;
}

const timer = setTimeout(() => fail("Market-data request timed out."), 25000);

socket.addEventListener("open", () => {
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

socket.addEventListener("message", (event) => {
  let frame;
  try {
    frame = JSON.parse(event.data);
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

socket.addEventListener("error", (event) => {
  const detail = typeof event.message === "string" ? ` ${event.message}` : "";
  fail(`Market-data WebSocket connection failed.${detail}`);
});
socket.addEventListener("close", (event) => {
  if (!finished) {
    fail(`Market-data WebSocket closed before returning candles (code ${event.code}).`);
  }
});
