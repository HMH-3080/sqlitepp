{
  "targets": [
    {
      "target_name": "sqlpp",
      "sources": ["sqlpp_addon.c"],
      "include_dirs": ["../include"],
      "conditions": [
        ["OS=='win'", {
          "libraries": ["<(module_root_dir)/libsqlpp.lib"]
        }]
      ]
    }
  ]
}
