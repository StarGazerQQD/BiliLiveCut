import { useLocation, useNavigate } from "react-router";
import { Button } from "@/components/ui/button";

export function EditorialBack() {
  const { state } = useLocation();
  const navigate = useNavigate();
  if (typeof state?.editorialOrigin !== "string") return null;
  return (
    <Button variant="link" onClick={() => navigate(-1)}>
      返回{state.editorialOrigin}
    </Button>
  );
}
