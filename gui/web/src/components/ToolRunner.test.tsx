import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { ToolRunner } from "./ToolRunner";

const fetchMock = vi.fn();
beforeEach(() => {
  fetchMock.mockReset();
  fetchMock.mockImplementation(async (url: string) => {
    if (url === "/api/live/tools") {
      return new Response(JSON.stringify({ items: [
        { name: "get_fuel_status", description: "Fuel left.", parameters: { properties: {} } },
        { name: "get_leaderboard", description: "Order.", parameters: { properties: { top_n: { type: "integer" } } } },
      ] }));
    }
    return new Response(JSON.stringify({ available: true, data: { total_cars: 20 }, reason: null, data_age: 0.1 }));
  });
  vi.stubGlobal("fetch", fetchMock);
});

describe("ToolRunner", () => {
  it("runs the chosen tool with its arguments and shows what the engineer would see", async () => {
    render(<ToolRunner />);
    await waitFor(() => expect(screen.getByText("Fuel left.")).toBeTruthy());
    fireEvent.change(screen.getByLabelText("Tool"), { target: { value: "get_leaderboard" } });
    fireEvent.change(screen.getByLabelText("top_n"), { target: { value: "3" } });
    fireEvent.click(screen.getByText("Run"));
    await waitFor(() => expect(screen.getByText(/"total_cars": 20/)).toBeTruthy());
    expect(fetchMock).toHaveBeenCalledWith("/api/live/tool/get_leaderboard?top_n=3", expect.anything());
  });
});
