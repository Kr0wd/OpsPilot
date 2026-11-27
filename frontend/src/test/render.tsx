import { render } from "@testing-library/react";
import type { ReactElement } from "react";
import { UserContext } from "../hooks";
import type { Role } from "../types";

/** Render a page as a signed-in user. Defaults to the most privileged role; pass a lower one to test gating. */
export function renderAs(ui: ReactElement, role: Role = "approver", name = "alice") {
  return render(<UserContext.Provider value={{ name, role }}>{ui}</UserContext.Provider>);
}
