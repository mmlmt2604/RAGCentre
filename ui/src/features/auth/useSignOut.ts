import { useNavigate } from "react-router";
import { useLogout } from "../../api/hooks";

/** End the session and go to the sign-in page, even if the server no longer knows the session. */
export function useSignOut() {
  const logout = useLogout();
  const navigate = useNavigate();
  return {
    pending: logout.isPending,
    // The answer is awaited here, not in a mutate callback: signing out empties the mutation cache.
    signOut: () => {
      void logout
        .mutateAsync()
        .catch(() => undefined)
        .finally(() => navigate("/login", { replace: true }));
    },
  };
}
