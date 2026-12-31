import { useState } from "react";
import { useInvalidate } from "@refinedev/core";
import { Checkbox } from "@/components/ui/checkbox";
import { responseError } from "../expenses/types";

/** Finance-only: hide this expense from planners and HR (POST /inquiry-api/expense/{name}/confidential). */
export function ConfidentialToggle({ piName, confidential }: { piName: string; confidential: boolean }) {
  const invalidate = useInvalidate();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function toggle(next: boolean) {
    setBusy(true);
    setError(null);
    try {
      const res = await fetch(`/inquiry-api/expense/${encodeURIComponent(piName)}/confidential`, {
        method: "POST",
        credentials: "include",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ confidential: next }),
      });
      if (!res.ok) throw await responseError(res, "Failed to update confidential flag");
      await invalidate({ resource: "Purchase Invoice", invalidates: ["list", "detail"], id: piName });
    } catch (err) {
      console.error("Expense confidential toggle failed", piName, err);
      setError(err instanceof Error ? err.message : "Something went wrong");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="flex flex-col gap-1">
      <label className="flex items-center gap-2 text-sm font-medium">
        <Checkbox checked={confidential} disabled={busy} onCheckedChange={(v) => void toggle(!!v)} />
        Confidential <span className="font-normal text-muted-foreground">hidden from everyone except Finance</span>
      </label>
      {error && <p role="alert" className="text-xs text-danger-soft-foreground">{error}</p>}
    </div>
  );
}
