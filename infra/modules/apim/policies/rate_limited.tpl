<policies>
  <inbound>
    <base />
    <rate-limit calls="${rate_limit_calls}" renewal-period="${rate_limit_period}" />
    <authentication-managed-identity resource="${mi_resource}" />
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