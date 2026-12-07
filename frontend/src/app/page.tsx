"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { AuthGate } from "@/components/AuthGate";
import { DashboardView } from "@/components/DashboardView";
import { getCurrentUser } from "@/lib/api";
import type { AuthSessionResponse, CurrentUser } from "@/lib/types";

export default function HomePage() {
  const [user, setUser] = useState<CurrentUser | null>(null);
  const [checkingAuth, setCheckingAuth] = useState(true);
  const authGenRef = useRef(0);
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    const gen = ++authGenRef.current;
    getCurrentUser()
      .then((current) => {
        if (mountedRef.current && authGenRef.current === gen) {
          setUser(current);
        }
      })
      .catch(() => {
        if (mountedRef.current && authGenRef.current === gen) {
          setUser(null);
        }
      })
      .finally(() => {
        if (mountedRef.current && authGenRef.current === gen) {
          setCheckingAuth(false);
        }
      });
  }, []);

  const refreshCurrentUser = useCallback((expectedUserId?: string) => {
    const gen = authGenRef.current;
    void getCurrentUser()
      .then((fresh) => {
        if (!mountedRef.current || authGenRef.current !== gen) {
          return;
        }
        setUser((prev) => {
          if (!prev || !fresh) {
            return prev;
          }
          if (expectedUserId && prev.id !== expectedUserId) {
            return prev;
          }
          return prev.id === fresh.id ? fresh : prev;
        });
      })
      .catch(() => {
        // Non-fatal quota refresh failure
      });
  }, []);

  const handleAuthenticated = useCallback(
    (session: AuthSessionResponse) => {
      authGenRef.current += 1;
      setUser({
        id: session.user_id,
        email: session.email,
        auth_provider: session.auth_provider,
        external_sub: null,
        is_demo: session.is_demo,
        expires_at: session.expires_at,
      });
      if (session.is_demo) {
        refreshCurrentUser(session.user_id);
      }
    },
    [refreshCurrentUser],
  );

  const handleLoggedOut = useCallback(() => {
    authGenRef.current += 1;
    setUser(null);
  }, []);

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

  return (
    <DashboardView
      user={user}
      onLoggedOut={handleLoggedOut}
      onRefreshUser={refreshCurrentUser}
    />
  );
}
