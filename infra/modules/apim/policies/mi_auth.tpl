<policies>
  <inbound>
    <base />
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