# The standard Terraform required-input idiom: no `default`, so the value has
# to come from terraform.tfvars. The value is fully known and must reach the
# IR, otherwise a branch written this way contributes nothing at all.
variable "cartservice_replicas" {
  type        = number
  description = "Cart service replica count"
}

variable "cartservice_cpu_request" {
  type = string
}

variable "cartservice_mem_limit" {
  type = string
}
