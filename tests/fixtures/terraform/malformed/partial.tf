variable "paymentservice_replicas" {
  type    = string
  default = "auto"
}

variable "shippingservice_replicas" {
  type = number
}

resource "kubernetes_deployment" "shippingservice" {
  spec {
    replicas = 2
  }
}
