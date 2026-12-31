terraform {
  required_version = ">= 1.11"

  required_providers {
    anthropic = {
      source  = "anthropics/anthropic"
      version = "~> 0.1.0"
    }
  }

  backend "s3" {
    bucket       = "nova-toll-tfstate-903859731897"
    key          = "nova-toll/factory/terraform.tfstate"
    region       = "us-east-1"
    use_lockfile = true
    encrypt      = true
    kms_key_id   = "alias/nova-toll-tfstate"
  }
}

variable "organization_id" {
  type = string
}

variable "workspace_id" {
  type = string
}

provider "anthropic" {
  organization_id = var.organization_id
  workspace_id    = var.workspace_id
}

locals {
  github_issue_tools = {
    worker = ["issue_read", "update_pull_request"]
    filer  = ["issue_read", "list_issues", "search_issues", "issue_write"]
  }

  agents = {
    worker = {
      name        = "tollchat-factory-worker"
      description = "Builds one TollChat issue on a branch for review, inferring intent where the issue leaves it open."
      prompt      = "worker"
      effort      = "medium"
      web         = true
      github      = local.github_issue_tools.worker
      verified    = true
    }
    reviewer = {
      name        = "tollchat-factory-reviewer"
      description = "Checks one factory branch against its issue and CLAUDE.md, and reports a verdict without changing anything."
      prompt      = "reviewer"
      effort      = "medium"
      web         = false
      github      = []
      verified    = true
    }
    log-triage = {
      name        = "tollchat-log-triage"
      description = "Reads the errors TollChat's development deployment logged in a day and files one GitHub issue for each new bug."
      prompt      = "log-triage"
      effort      = "high"
      web         = false
      github      = local.github_issue_tools.filer
    }
    remediate = {
      name        = "tollchat-remediate"
      description = "Assesses one outage of a VDOT feed fetcher from the evidence AWS holds and files a GitHub issue when a code change would fix it."
      prompt      = "remediate"
      effort      = "high"
      web         = false
      github      = local.github_issue_tools.filer
    }
    corpus-remediate = {
      name        = "tollchat-corpus-remediate"
      description = "Assesses one broken corpus refresh, finds where a moved document went, and files a GitHub issue when a code change would fix it."
      prompt      = "corpus-remediate"
      effort      = "high"
      web         = true
      github      = local.github_issue_tools.filer
    }
    rate-check-dtr = {
      name        = "tollchat-rate-check-dtr"
      description = "Checks the Dulles Toll Road's published toll rates against TollChat's and files a GitHub issue when one changed."
      prompt      = "rate-check"
      effort      = "high"
      web         = true
      github      = local.github_issue_tools.filer
    }
    rate-check-greenway = {
      name        = "tollchat-rate-check-greenway"
      description = "Checks the Dulles Greenway's published toll rates against TollChat's and files a GitHub issue when one changed."
      prompt      = "rate-check"
      effort      = "high"
      web         = true
      github      = local.github_issue_tools.filer
    }
    rate-check-aaa = {
      name        = "tollchat-rate-check-aaa"
      description = "Chooses the AAA driving-cost figure that best represents Northern Virginia commuters and files a GitHub issue when TollChat's differs."
      prompt      = "rate-check"
      effort      = "high"
      web         = true
      github      = local.github_issue_tools.filer
    }
    rate-check-income = {
      name        = "tollchat-rate-check-income"
      description = "Checks the Census Bureau's median household income for the Washington metro area and files a GitHub issue when a new vintage changed it."
      prompt      = "rate-check"
      effort      = "high"
      web         = true
      github      = local.github_issue_tools.filer
    }
    corpus-quarantine = {
      name        = "tollchat-corpus-quarantine"
      description = "Reads each quarantined corpus document and rewrites its catalog so it passes the silver audit, changing nothing else."
      prompt      = "corpus-quarantine"
      effort      = "high"
      web         = false
      github      = []
    }
    corpus-research = {
      name        = "tollchat-corpus-research"
      description = "Each month, searches for public toll documents the corpus does not track yet and lists the URLs to add or drop, writing nothing."
      prompt      = "corpus-research"
      effort      = "high"
      web         = false
      github      = []
    }
    finops = {
      name        = "tollchat-finops"
      description = "Each month, explains TollChat's AWS spend in both accounts from billing figures and the repository and ranks what could cost less, changing nothing."
      prompt      = "finops"
      effort      = "high"
      web         = true
      github      = []
    }
    rate-review = {
      name        = "tollchat-rate-review"
      description = "Independently re-reads the publisher's figures behind one rate issue and approves it or sends findings back, without changing anything."
      prompt      = "rate-review"
      effort      = "high"
      web         = true
      github      = ["issue_read"]
    }
  }

  environments = {
    tollchat-box-read   = "Self-hosted read sandbox on the factory box for TollChat reviews and docs checks; its proxy holds no push credential."
    tollchat-box-write  = "Self-hosted write sandbox on the factory box for TollChat builds; its proxy pushes to this repository."
    tollchat-box-corpus = "Self-hosted corpus sandbox on the factory box: one-hour AWS credentials that read and write dev corpus documents and catalogs, and web search through its proxy; no push credential."
  }

  vaults = {
    tollchat-github = "tollchat-factory-github"
  }
}

resource "anthropic_beta_agent" "verifier" {
  name        = "tollchat-factory-verifier"
  description = "Writes a failing test and an acceptance test for one TollChat issue before the change, then reruns them unchanged after it, for the worker or reviewer that calls it."
  model       = { id = "claude-sonnet-5-5", effort = "high" }
  system      = trimspace(file("${path.module}/agents/verifier.md"))
  tools = [{
    agent_toolset_20260401 = {
      default_config = { permission_policy = "always_allow" }
      configs = [
        { web_fetch = { enabled = false } },
        { web_search = { enabled = false } },
      ]
    }
  }]
}

resource "anthropic_beta_agent" "factory" {
  for_each = local.agents

  name        = each.value.name
  description = each.value.description
  model       = { id = "claude-sonnet-5-5", effort = each.value.effort }
  system      = trimspace(file("${path.module}/agents/${each.value.prompt}.md"))

  mcp_servers = length(each.value.github) == 0 ? null : [
    { url = { name = "github", url = "https://api.githubcopilot.com/mcp/" } },
  ]

  multiagent = try(each.value.verified, false) ? {
    multiagent_20261001 = {
      subagents = {
        enabled = {
          inline_agents     = "disabled"
          predefined_agents = [{ agent = { id = anthropic_beta_agent.verifier.id } }]
        }
      }
      workflows = { disabled = {} }
      advisor   = { disabled = {} }
    }
  } : null

  tools = concat(
    [{
      agent_toolset_20260401 = {
        default_config = { permission_policy = "always_allow" }
        configs = [
          { web_fetch = { enabled = each.value.web } },
          { web_search = { enabled = each.value.web } },
        ]
      }
    }],
    length(each.value.github) == 0 ? [] : [{
      mcp_toolset = {
        mcp_server_name = "github"
        default_config  = { enabled = false }
        configs         = [for tool in each.value.github : { name = tool, enabled = true, permission_policy = "always_allow" }]
      }
    }],
  )
}

moved {
  from = anthropic_beta_agent.factory["rate-check"]
  to   = anthropic_beta_agent.factory["rate-check-dtr"]
}

resource "anthropic_beta_environment" "factory" {
  for_each = local.environments

  name        = each.key
  description = each.value
  config      = { self_hosted = {} }
}

resource "anthropic_beta_vault" "factory" {
  for_each = local.vaults

  display_name = each.value
}

output "lock" {
  description = "The IDs dispatch.py reads from claude-lock.json on the factory-state branch."
  value = {
    resources = merge(
      { for key, agent in anthropic_beta_agent.factory : key => { id = agent.id } },
      { for key, environment in anthropic_beta_environment.factory : key => { id = environment.id } },
      { for key, vault in anthropic_beta_vault.factory : key => { id = vault.id } },
    )
  }
}
