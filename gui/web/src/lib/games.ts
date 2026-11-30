// Game names for display (config and the database store game ids such as "acc").

import { useEffect, useState } from "react";
import { api } from "./api";

export interface GameInfo {
  id: string;
  name: string;
  config_section: string | null;
}

let cache: Promise<GameInfo[]> | null = null;

export function loadGames(): Promise<GameInfo[]> {
  cache ??= api.get<{ items: GameInfo[] }>("/api/games").then((r) => r.items ?? []).catch(() => {
    cache = null;
    return [];
  });
  return cache;
}

/** Game id -> name; ids show as themselves until the list has loaded (or for unknown games). */
export function useGameNames(): (id: string | null | undefined) => string {
  const [names, setNames] = useState<Record<string, string>>({});
  useEffect(() => {
    let alive = true;
    loadGames().then((games) => alive && setNames(Object.fromEntries(games.map((g) => [g.id, g.name]))));
    return () => { alive = false; };
  }, []);
  return (id) => (id ? names[id] ?? id : "–");
}

export function useGames(): GameInfo[] {
  const [games, setGames] = useState<GameInfo[]>([]);
  useEffect(() => {
    let alive = true;
    loadGames().then((g) => alive && setGames(g));
    return () => { alive = false; };
  }, []);
  return games;
}
