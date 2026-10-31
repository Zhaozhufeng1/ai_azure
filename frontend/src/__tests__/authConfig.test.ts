/**
 * Phase 5.5 — Auth config
 *
 * Verify that the authConfig module exports the expected values
 * and that the MSAL instance is created successfully.
 */
import { describe, it, expect } from "vitest";

describe("authConfig", () => {
  it("exports required values", async () => {
    // We use dynamic import so that Vite env vars are available.
    const mod = await import("../authConfig");

    expect(mod).toHaveProperty("msalInstance");
    expect(mod).toHaveProperty("loginRequest");
    expect(mod).toHaveProperty("apiScope");
    expect(mod).toHaveProperty("apiBaseUrl");

    // loginRequest should have a scopes array
    expect(Array.isArray(mod.loginRequest.scopes)).toBe(true);
  });

  it("msalInstance is a PublicClientApplication", async () => {
    const { PublicClientApplication } = await import("@azure/msal-browser");
    const mod = await import("../authConfig");

    expect(mod.msalInstance).toBeInstanceOf(PublicClientApplication);
  });

  it("apiBaseUrl defaults to /supervisor", async () => {
    const mod = await import("../authConfig");
    expect(mod.apiBaseUrl).toBe("/supervisor");
  });
});