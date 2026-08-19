variable "checkoutservice_cpu_request" {
  type    = string
  default = "300m"
}

variable "checkoutservice_memory_limit" {
  type    = string
  default = "512m"
}

variable "peak_qps" {
  type    = number
  default = 1200
}

locals {
  redis_cart_max_clients = 256
}

resource "kubernetes_deployment" "cartservice" {
  spec {
    replicas = 5
  }
}

resource "kubernetes_deployment" "checkoutservice" {
  spec {
    replicas = 2

    template {
      spec {
        container {
          name = "server"

          resources {
            limits = {
              cpu = "2"
            }
          }
        }
      }
    }
  }
}

resource "kubernetes_deployment" "frontend" {
  spec {
    replicas = var.peak_qps > 800 ? 12 : 4
  }
}

resource "aws_db_parameter_group" "ordersdb" {
  family = "postgres14"

  parameter {
    name  = "max_connections"
    value = "800"
  }
}
