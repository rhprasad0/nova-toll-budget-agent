import {
  for_each = {
    worker             = "agent_01Y8aT4NryjgTqtipBqBssyY"
    reviewer           = "agent_011ssC4G41v97wCzCAjg8iQU"
    chaos-lab-worker   = "agent_016wWemH675CebZiFiMKy3GA"
    chaos-lab-reviewer = "agent_01KQtABYB5RSKemsxsNxcFKt"
    bug-finder         = "agent_01RDW1p25gFspLcj1vNpa92y"
  }
  to = anthropic_beta_agent.factory[each.key]
  id = each.value
}

import {
  for_each = {
    tollchat-box-read   = "env_01LmwXcuLPzGxoDS8LdVxCE7"
    tollchat-box-write  = "env_01Kn446Kycj5HTnkVFnaXriT"
    chaos-lab-box-read  = "env_01Vu6CXFxxaa3WqYFDHGwTjc"
    chaos-lab-box-write = "env_01XfNfSzaYPFUu6oH6C2qusm"
  }
  to = anthropic_beta_environment.factory[each.key]
  id = each.value
}

import {
  for_each = {
    tollchat-github  = "vlt_011Ch7Hzd1ETjAF2Z5WqowC6"
    chaos-lab-github = "vlt_011ChQEE141Cbf9bC7hoyLvA"
  }
  to = anthropic_beta_vault.factory[each.key]
  id = each.value
}
