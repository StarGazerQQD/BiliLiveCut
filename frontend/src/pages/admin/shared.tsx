import type { ReactNode } from "react";

export function SetupPanel({
  description,
  actions,
  children,
}: {
  title: string;
  description?: string;
  actions?: ReactNode;
  children: ReactNode;
}) {
  return (
    <div className="space-y-5">
      <p className="text-sm leading-7 text-muted-foreground">{description}</p>
      <div className="flex flex-wrap gap-2">{actions}</div>
      {children}
    </div>
  );
}
