variable "cartservice_replicas" {
  type    = number
  default = 3
}

variable "cartservice_max_clients" {
  type    = number
  default = 64
}

variable "cartservice_conn_per_pod" {
  type    = number
  default = 8
}
