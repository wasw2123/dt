"use client";

import { useEffect, useState } from "react";
import { AuthGate } from "@/components/AuthGate";
import { DashboardView } from "@/components/DashboardView";
import { getCurrentUser } from "@/lib/api";
import type { AuthSessionResponse, CurrentUser } from "@/lib/types";

export default function HomePage() {
  const [user, setUser] = useState<CurrentUser | null>(null);
  const [checkingAuth, setCheckingAuth] = useState(true);

  useEffect(() => {
    let cancelled = false;
    getCurrentUser()
      .then((current) => {
        if (!cancelled) {
          setUser(current);
        }
      })
      .catch(() => {
        if (!cancelled) {
          setUser(null);
        }
      })
      .finally(() => {
        if (!cancelled) {
          setCheckingAuth(false);
        }
      });
    return () => {
      cancelled = true;
    };
  }, []);

  function handleAuthenticated(session: AuthSessionResponse) {
    setUser({
      id: session.user_id,
      email: session.email,
      auth_provider: session.auth_provider,
      external_sub: null,
      is_demo: session.is_demo,
      expires_at: session.expires_at,
    });
    if (session.is_demo) {
      void getCurrentUser()
        .then((fresh) => setUser(fresh))
        .catch(() => {
          // Non-fatal quota refresh failure
        });
    }
  }

  if (checkingAuth) {
    return (
      <main className="flex min-h-screen items-center justify-center text-sm text-slate-500">
        세션 상태 확인 중...
      </main>
    );
  }

  if (!user) {
    return <AuthGate onAuthenticated={handleAuthenticated} />;
  }

  return <DashboardView user={user} onLoggedOut={() => setUser(null)} />;
}
