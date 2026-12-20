import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import App from "./App";
import { AuthGate } from "./components/SignIn";
import { ToastProvider } from "./components/ui";
import "./index.css";

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <ToastProvider>
      <AuthGate>{(me, signOut) => <App me={me} onSignOut={signOut} />}</AuthGate>
    </ToastProvider>
  </StrictMode>,
);
