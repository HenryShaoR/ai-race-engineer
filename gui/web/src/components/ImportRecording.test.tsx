import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { ImportRecording, type ImportInfo } from "./ImportRecording";

const fetchMock = vi.fn();
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });

function serve(importStates: ImportInfo[], post: Response) {
  fetchMock.mockImplementation(async (url: string, init?: RequestInit) => {
    if (url === "/api/recordings") return json({ items: [{ path: "spa.rec", name: "spa", size: 2048, mtime: 0 }] });
    if (init?.method === "POST") return post;
    return json(importStates.length > 1 ? importStates.shift() : importStates[0]);
  });
}

const idle: ImportInfo = { state: "idle", recording: null, error: null, finished_at: null };

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal("fetch", fetchMock);
});

describe("ImportRecording", () => {
  it("imports the chosen recording and refreshes the list when it is done", async () => {
    serve([idle, { ...idle, state: "done", recording: "spa.rec" }],
          json({ ...idle, state: "running", recording: "spa.rec" }));
    const onImported = vi.fn();
    render(<ImportRecording onImported={onImported} />);
    await waitFor(() => expect(screen.getByText("spa (2 KB)")).toBeTruthy());
    fireEvent.click(screen.getByText("Import recording"));
    await waitFor(() => expect(screen.getByText("Importing…")).toBeTruthy());
    const body = JSON.parse(String(fetchMock.mock.calls.find((c) => c[1]?.method === "POST")?.[1].body));
    expect(body).toEqual({ replay_path: "spa.rec" });
    await waitFor(() => expect(onImported).toHaveBeenCalled(), { timeout: 3000 });
    expect(screen.getByText("Imported spa.rec.")).toBeTruthy();
  });

  it("says why an import was refused", async () => {
    serve([idle], json({ error: "This recording looks imported already (session 3); delete that session first" }, 409));
    render(<ImportRecording onImported={vi.fn()} />);
    await waitFor(() => expect(screen.getByText("spa (2 KB)")).toBeTruthy());
    fireEvent.click(screen.getByText("Import recording"));
    await waitFor(() => expect(screen.getByText(/imported already \(session 3\)/)).toBeTruthy());
  });
});
