export PATH="$HOME/bin:$PATH" && cd infra && nohup terraform apply \
  -var="subscription_id=1129899c-6b1d-4702-8e91-d5aa8b9b91bc" \
  -var="tenant_id=fedaeb04-6197-41d7-90fd-5a1d62382e51" \
  -var="github_organization=zach-zhao1" -var="github_repository=IGM_pilot1" \
  -auto-approve \
  > tf-apply.log 2>&1 &&