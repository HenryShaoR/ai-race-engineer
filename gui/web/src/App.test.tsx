import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { DebugGroup } from "./App";

// App imports every page; uPlot needs a real browser.
vi.mock("./components/TimeSeries", () => ({ TimeSeries: () => null }));
vi.mock("./components/Chart", () => ({ Chart: () => null }));

const renderAt = (path: string) => render(<MemoryRouter initialEntries={[path]}><DebugGroup /></MemoryRouter>);

describe("the debug group in the sidebar", () => {
  beforeEach(() => localStorage.clear());

  it("is folded by default and opens on click, remembering it", () => {
    const { unmount } = renderAt("/");
    expect(screen.queryByText("Engineer")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /debug/i }));
    expect(screen.getByText("Engineer")).toBeTruthy();
    expect(screen.getByText("Processes")).toBeTruthy();
    unmount();
    renderAt("/sessions");
    expect(screen.getByText("Engineer")).toBeTruthy(); // still open
  });

  it("opens on its own pages and can still be folded there", () => {
    renderAt("/processes");
    expect(screen.getByText("Processes")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /debug/i }));
    expect(screen.queryByText("Processes")).toBeNull();
  });
});
