#!/usr/bin/env ruby
# frozen_string_literal: true

# Compatibility entry point for building the TeamHarness QwenPaw plugin
# archive directly from a generic plugin bundle. New callers should use the
# Harness packaging entry instead:
#
#   make -C <harness> package-plugin PLUGIN_DIR=<bundle dir> OUT_DIR=<out dir>
#
# Usage:
#   OUT_DIR=<out dir> ruby adapters/teamharness/scripts/build-qwenpaw-plugin.rb <plugin dir or plugin.yaml>
require "pathname"

require_relative "../../../scripts/qwenpaw_plugin_builder"

manifest_path = Pathname.new(ARGV[0] || "plugins/teamharness/plugin.yaml").expand_path
plugin_root = QwenPawPluginBuilder.resolve_plugin_root(manifest_path)
repo_root = plugin_root.ascend.find { |path| (path / ".git").exist? } || plugin_root
out_dir = Pathname.new(ENV["OUT_DIR"] || (repo_root / "dist/adapters/qwenpaw").to_s).expand_path

begin
  result = QwenPawPluginBuilder.build(
    plugin_dir: plugin_root,
    adapter_root: Pathname.new(__dir__).parent,
    out_dir: out_dir
  )
rescue QwenPawPluginBuilder::BuildError => e
  abort("ERROR: #{e.message}")
end

puts result[:versioned_zip]
