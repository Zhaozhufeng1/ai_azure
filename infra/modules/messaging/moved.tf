# One-off migration (agent registry): the HR and research subscriptions moved
# from one resource each to for_each over the specialists. Nothing is
# recreated. Delete this file once every stage has applied it.

moved {
  from = azurerm_servicebus_subscription.hr
  to   = azurerm_servicebus_subscription.specialist["hr"]
}

moved {
  from = azurerm_servicebus_subscription_rule.hr_filter
  to   = azurerm_servicebus_subscription_rule.specialist_filter["hr"]
}

moved {
  from = azurerm_servicebus_subscription.research
  to   = azurerm_servicebus_subscription.specialist["research"]
}

moved {
  from = azurerm_servicebus_subscription_rule.research_filter
  to   = azurerm_servicebus_subscription_rule.specialist_filter["research"]
}
