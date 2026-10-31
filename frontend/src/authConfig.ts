import {
  PublicClientApplication,
  Configuration,
  LogLevel,
} from "@azure/msal-browser";

const tenantId = import.meta.env.VITE_AAD_TENANT_ID as string;
const clientId = import.meta.env.VITE_AAD_CLIENT_ID as string;

export const apiScope = import.meta.env.VITE_API_SCOPE as string;
// Same-origin path: Front Door routes /supervisor/* to the APIM `supervisor` API.
export const apiBaseUrl = (import.meta.env.VITE_API_BASE_URL as string) ?? "/supervisor";

const msalConfig: Configuration = {
  auth: {
    clientId,
    authority: `https://login.microsoftonline.com/${tenantId}`,
    redirectUri: window.location.origin,
  },
  cache: {
    cacheLocation: "sessionStorage",
  },
  system: {
    loggerOptions: {
      logLevel: LogLevel.Warning,
      loggerCallback: () => {},
    },
  },
};

export const msalInstance = new PublicClientApplication(msalConfig);

export const loginRequest = {
  scopes: [apiScope],
};
