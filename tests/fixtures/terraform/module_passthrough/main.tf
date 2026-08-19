variable "cartservice_replicas" {
  type    = number
  default = 3
}

variable "cartservice_max_clients" {
  type    = number
  default = 64
}

module "cart" {
  source = "./modules/cart"

  # A pass-through wires the caller's variable into the child module. It pins
  # nothing, so the declared default is still the value of this branch.
  cartservice_replicas = var.cartservice_replicas

  # A literal, by contrast, really is a decision.
  cartservice_max_clients = 256
}
