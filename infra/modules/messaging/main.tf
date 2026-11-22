variable "name_prefix" { type = string }
variable "location" { type = string }
variable "resource_group_name" { type = string }
# The specialists (infra/agents.yaml): one subscription each.
variable "specialists" { type = list(string) }
variable "tags" { type = map(string) }

# Service Bus Namespace for async agent workflow orchestration.
# Standard tier supports topics, subscriptions, and sessions.
resource "azurerm_servicebus_namespace" "main" {
  name                = "sb-${var.name_prefix}"
  location            = var.location
  resource_group_name = var.resource_group_name
  sku                 = "Standard"
  tags                = var.tags
}

# Topic for agent task messages.
# Each user request becomes a message with a session ID for correlation.
resource "azurerm_servicebus_topic" "agent_tasks" {
  name         = "agent-tasks"
  namespace_id = azurerm_servicebus_namespace.main.id

  # Enable sessions so the supervisor can correlate request/reply pairs
  requires_duplicate_detection = false
  support_ordering             = true
  max_size_in_megabytes        = 1024
  default_message_ttl          = "PT5M" # 5 minutes TTL
}

# One subscription per specialist; it only receives messages with
# target = '<specialist>'.
resource "azurerm_servicebus_subscription" "specialist" {
  for_each            = toset(var.specialists)
  name                = each.key
  topic_id            = azurerm_servicebus_topic.agent_tasks.id
  max_delivery_count  = 3
  requires_session    = true
  default_message_ttl = "PT5M"
  # No auto_delete_on_idle: it deletes the subscription itself (not idle
  # sessions), and agents scale to zero, so subscriptions are often idle.
  # Stuck messages are bounded by default_message_ttl + max_delivery_count.
}

resource "azurerm_servicebus_subscription_rule" "specialist_filter" {
  for_each        = toset(var.specialists)
  name            = "${each.key}-filter"
  subscription_id = azurerm_servicebus_subscription.specialist[each.key].id
  filter_type     = "SqlFilter"
  sql_filter      = "target = '${each.key}'"
}

# Subscription for Supervisor replies — receives completed task results
resource "azurerm_servicebus_subscription" "supervisor_replies" {
  name                = "supervisor-replies"
  topic_id            = azurerm_servicebus_topic.agent_tasks.id
  max_delivery_count  = 3
  requires_session    = true
  default_message_ttl = "PT5M"
}

# SQL filter rule for Supervisor replies: only route reply messages
resource "azurerm_servicebus_subscription_rule" "supervisor_replies_filter" {
  name            = "supervisor-replies-filter"
  subscription_id = azurerm_servicebus_subscription.supervisor_replies.id
  filter_type     = "SqlFilter"
  sql_filter      = "message_type = 'reply'"
}

# Supervisor inbox: user requests accepted by POST /a2a/tasks (via APIM) and
# queued for the supervisor's inbox worker. Service Bus is in front of every
# agent: no agent answers a task over HTTP. The session ID is the task ID.
resource "azurerm_servicebus_subscription" "supervisor_inbox" {
  name                = "supervisor-inbox"
  topic_id            = azurerm_servicebus_topic.agent_tasks.id
  max_delivery_count  = 3
  requires_session    = true
  default_message_ttl = "PT5M"
}

resource "azurerm_servicebus_subscription_rule" "supervisor_inbox_filter" {
  name            = "supervisor-inbox-filter"
  subscription_id = azurerm_servicebus_subscription.supervisor_inbox.id
  filter_type     = "SqlFilter"
  sql_filter      = "target = 'supervisor' AND message_type = 'request'"
}

# No SAS authorization rule: agents authenticate with their managed identities
# and get least-privilege data roles in the identity module.

output "servicebus_namespace_id" {
  value = azurerm_servicebus_namespace.main.id
}

output "servicebus_namespace_endpoint" {
  value = azurerm_servicebus_namespace.main.endpoint
}

output "servicebus_topic_name" {
  value = azurerm_servicebus_topic.agent_tasks.name
}

output "servicebus_topic_id" {
  value = azurerm_servicebus_topic.agent_tasks.id
}

# Subscription each agent receives from, keyed by agent name.
output "servicebus_subscription_ids" {
  value = merge(
    { supervisor = azurerm_servicebus_subscription.supervisor_replies.id },
    { for k, sub in azurerm_servicebus_subscription.specialist : k => sub.id },
  )
}

output "servicebus_supervisor_inbox_id" {
  value = azurerm_servicebus_subscription.supervisor_inbox.id
}

output "servicebus_supervisor_inbox_name" {
  value = azurerm_servicebus_subscription.supervisor_inbox.name
}

output "servicebus_fully_qualified_namespace" {
  value = azurerm_servicebus_namespace.main.endpoint
}