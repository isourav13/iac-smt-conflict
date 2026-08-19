# The same two knobs again, this time as camelCase `variable` names. Both the
# service case and the knob spelling differ from casing_camel, and neither is
# allowed to change the variable name.
variable "cartService_replicaCount" {
  type    = number
  default = 7
}

variable "cartService_cpuLimit" {
  type    = string
  default = "250m"
}
