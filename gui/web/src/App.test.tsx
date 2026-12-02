import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { DebugGroup, HostPage, SideBar } from "./App";
import { initialState, useLive } from "./stores/live";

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

describe("roles", () => {
  afterEach(() => useLive.setState(initialState));
  const sidebar = () => render(<MemoryRouter><SideBar /></MemoryRouter>);
  const hostPage = () => render(<MemoryRouter><HostPage><p>secret settings</p></HostPage></MemoryRouter>);

  it("gives the host every page, the debug group and the process status", () => {
    useLive.setState({ role: "host", connected: true });
    sidebar();
    expect(screen.getByText("Config")).toBeTruthy();
    expect(screen.getByRole("button", { name: /debug/i })).toBeTruthy();
    expect(screen.getByText("Sampler")).toBeTruthy();
    expect(screen.queryByText("view only")).toBeNull();
  });

  it("shows a viewer only Live and Sessions, marked view only", () => {
    useLive.setState({ role: "viewer", connected: true });
    sidebar();
    expect(screen.getByText("Live")).toBeTruthy();
    expect(screen.getByText("Sessions")).toBeTruthy();
    expect(screen.queryByText("Config")).toBeNull();
    expect(screen.queryByRole("button", { name: /debug/i })).toBeNull();
    expect(screen.queryByText("Sampler")).toBeNull();
    expect(screen.getByText("view only")).toBeTruthy();
  });

  it("opens host pages only on the host, and shows nothing until the role is known", () => {
    const { unmount } = hostPage();
    expect(screen.queryByText("secret settings")).toBeNull();
    expect(screen.queryByText(/view only/i)).toBeNull();
    unmount();
    useLive.setState({ role: "viewer" });
    const viewer = hostPage();
    expect(screen.queryByText("secret settings")).toBeNull();
    expect(screen.getByText(/view only/i)).toBeTruthy();
    viewer.unmount();
    useLive.setState({ role: "host" });
    hostPage();
    expect(screen.getByText("secret settings")).toBeTruthy();
  });
});
