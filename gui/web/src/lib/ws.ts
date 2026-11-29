// The /ws connection: subscribes, feeds every message to the live store, reconnects with backoff.

import { useLive } from "../stores/live";
import { wsUrl } from "./api";
import type { ServerMessage } from "./types";

const TOPICS = ["state", "events", "turns", "proc", "agent", "log:sampler", "log:agent"];

export function connectLive(): () => void {
  let socket: WebSocket | null = null;
  let retry = 0;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let closed = false;
  const { dispatch, setConnected } = useLive.getState();

  const open = () => {
    socket = new WebSocket(wsUrl());
    socket.onopen = () => {
      retry = 0;
      setConnected(true);
      socket?.send(JSON.stringify({ t: "sub", topics: TOPICS }));
    };
    socket.onmessage = (ev) => {
      try {
        dispatch(JSON.parse(ev.data) as ServerMessage);
      } catch (err) {
        console.error("Bad live message", err);
      }
    };
    socket.onclose = () => {
      setConnected(false);
      if (closed) return;
      const delay = Math.min(10_000, 500 * 2 ** retry++);
      timer = setTimeout(open, delay);
    };
  };

  open();
  return () => {
    closed = true;
    clearTimeout(timer);
    socket?.close();
  };
}
