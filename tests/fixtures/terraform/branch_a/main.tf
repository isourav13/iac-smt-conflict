variable "cartservice_replicas" {
  type        = number
  description = "Cart service replica count"
  default     = 3
}

variable "peak_qps" {
  type    = number
  default = 1000
}

variable "aws_region" {
  type    = string
  default = "us-east-1"
}

locals {
  redis_cart_max_clients = 128
  environment            = "staging"
}

resource "kubernetes_deployment" "checkoutservice" {
  metadata {
    name = "checkoutservice"
  }

  spec {
    replicas = 4

    template {
      spec {
        container {
          name  = "server"
          image = "gcr.io/demo/checkoutservice:v1"

          resources {
            requests = {
              cpu    = "200m"
              memory = "64Mi"
            }
            limits {
              cpu    = "500m"
              memory = "128Mi"
            }
          }
        }
      }
    }
  }
}

resource "kubernetes_deployment" "frontend" {
  spec {
    replicas = var.peak_qps > 500 ? 10 : 3
  }
}

resource "aws_db_parameter_group" "ordersdb" {
  family = "postgres14"

  parameter {
    name  = "max_connections"
    value = "500"
  }
}
