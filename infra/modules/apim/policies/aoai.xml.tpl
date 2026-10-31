<!--
  APIM inbound policy for Azure AI Foundry (OpenAI) backend.
  - Validates the Entra ID access token (JWT) against the agents app registration.
  - Accepts user tokens (supervisor, ingestion: `scp` claim) and app-only tokens
    only with the Agent app role (specialists' managed identities, which never
    receive the user's agents token). Other app tokens get 403.
  - Limits calls per subscription key (rate-limit; the per-key variant is not
    available in the Consumption SKU). The agents share one key, so this is a
    ceiling for the whole system; over it APIM returns 429 with Retry-After.
  - Authenticates to Azure OpenAI using APIM's system-assigned managed identity.
  Rendered with templatefile(): $${...} are Terraform variables, {{...}} APIM named values.
-->
<policies>
  <inbound>
    <base />
    <validate-jwt header-name="Authorization" failed-validation-httpcode="401" require-scheme="Bearer" output-token-variable-name="jwt">
      <openid-config url="https://login.microsoftonline.com/{{tenant-id}}/v2.0/.well-known/openid-configuration" />
      <audiences>
        <audience>api://igm-pilot-agents</audience>
        <!-- Entra v2 tokens carry the client ID as aud. -->
        <audience>{{agents-app-client-id}}</audience>
      </audiences>
    </validate-jwt>
    <choose>
      <when condition="@{
        var claims = ((Jwt)context.Variables[&quot;jwt&quot;]).Claims;
        var isUser = claims.ContainsKey(&quot;scp&quot;);
        var isAgent = claims.ContainsKey(&quot;roles&quot;) &amp;&amp; Array.IndexOf(claims[&quot;roles&quot;], &quot;Agent&quot;) >= 0;
        return !(isUser || isAgent);
      }">
        <return-response>
          <set-status code="403" reason="Forbidden" />
        </return-response>
      </when>
    </choose>
    <rate-limit calls="${rate_limit_calls}" renewal-period="${rate_limit_period}" />
    <!-- Use APIM's managed identity to authenticate to Azure OpenAI. -->
    <authentication-managed-identity resource="https://cognitiveservices.azure.com" />
  </inbound>
  <backend>
    <base />
  </backend>
  <outbound>
    <base />
  </outbound>
  <on-error>
    <base />
  </on-error>
</policies>
