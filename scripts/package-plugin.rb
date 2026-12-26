#!/usr/bin/env ruby
# frozen_string_literal: true

# Package a runtime-neutral AgentTeamPlugin bundle as QwenPaw-native archives
# and declare them in OUT_DIR/native-artifacts.json.
#
# Usage:
#   make -C <harness> package-plugin PLUGIN_DIR=<bundle dir> OUT_DIR=<out dir>
#   PLUGIN_DIR=<bundle dir> OUT_DIR=<out dir> ruby scripts/package-plugin.rb
#
# The bundle directory contains plugin.yaml, prompts/, skills/ and mcp/.
# The Harness resolves the matching QwenPaw adapter from plugins metadata.name;
# callers never pass adapter paths or native metadata.
require "fileutils"
require "json"
require "pathname"
require "tmpdir"

require_relative "qwenpaw_plugin_builder"

USAGE = "Usage: package-plugin.rb --plugin-dir DIR --out-dir DIR\n" \
        "       PLUGIN_DIR=DIR OUT_DIR=DIR ruby scripts/package-plugin.rb"

def fail!(message, code = 1)
  warn "ERROR: #{message}"
  exit code
end

plugin_dir_arg = ENV["PLUGIN_DIR"].to_s
out_dir_arg = ENV["OUT_DIR"].to_s
args = ARGV.dup
until args.empty?
  arg = args.shift
  case arg
  when "--plugin-dir"
    plugin_dir_arg = args.shift or fail!("--plugin-dir requires a value", 2)
  when "--out-dir"
    out_dir_arg = args.shift or fail!("--out-dir requires a value", 2)
  when "-h", "--help"
    puts USAGE
    exit 0
  else
    fail!("unknown argument: #{arg}\n#{USAGE}", 2)
  end
end

fail!("PLUGIN_DIR is required\n#{USAGE}", 2) if plugin_dir_arg.strip.empty?
fail!("OUT_DIR is required\n#{USAGE}", 2) if out_dir_arg.strip.empty?

plugin_dir = Pathname.new(plugin_dir_arg).expand_path
out_dir = Pathname.new(out_dir_arg).expand_path
declaration_path = out_dir / "native-artifacts.json"

# Fail closed: a failed invocation must never leave a declaration behind.
FileUtils.rm_f(declaration_path) if out_dir.exist?

begin
  metadata = QwenPawPluginBuilder.package_identity(plugin_dir)
rescue QwenPawPluginBuilder::BuildError => e
  fail!(e.message)
end

plugin_root = metadata[:plugin_root]
name = metadata[:name]
version = metadata[:version]
package_id = metadata[:package_id]
artifact_stem = metadata[:artifact_stem]
stable_artifact = metadata[:stable_artifact]

out_dir.mkpath
# Drop zips from an earlier run of this same plugin/version, so a failed run
# cannot leave stale artifacts next to a missing declaration.
[
  out_dir / "#{artifact_stem}-#{version}.zip",
  (stable_artifact ? out_dir / "#{artifact_stem}.zip" : nil)
].compact.each { |path| FileUtils.rm_f(path) }

revision = QwenPawPluginBuilder.harness_revision
if revision.nil? || revision.empty?
  fail!(
    "cannot determine QwenPaw Harness revision for #{QwenPawPluginBuilder.harness_root}; " \
    "run from a git checkout or set HARNESS_REVISION"
  )
end

begin
  Dir.mktmpdir(".package-plugin-", out_dir.to_s) do |tmp|
    tmp_out = Pathname.new(tmp)
    result = QwenPawPluginBuilder.build(
      plugin_dir: plugin_root,
      out_dir: tmp_out
    )

    artifacts = [result[:versioned_zip], result[:stable_zip]].compact.map do |path|
      source = Pathname.new(path)
      target = out_dir / source.basename
      FileUtils.rm_f(target)
      FileUtils.mv(source.to_s, target.to_s)
      { "name" => target.basename.to_s, "sha256" => QwenPawPluginBuilder.sha256(target) }
    end

    declaration = {
      "schemaVersion" => 1,
      "harness" => {
        "name" => QwenPawPluginBuilder::HARNESS_NAME,
        "revision" => revision
      },
      "plugin" => {
        "name" => result[:name],
        "version" => result[:version]
      },
      "artifacts" => artifacts.sort_by { |artifact| artifact["name"] }
    }

    tmp_manifest = out_dir / ".native-artifacts.json.tmp.#{Process.pid}"
    File.write(tmp_manifest, "#{JSON.pretty_generate(declaration)}\n", encoding: "UTF-8")
    File.rename(tmp_manifest.to_s, declaration_path.to_s)
    puts declaration_path
  end
rescue QwenPawPluginBuilder::BuildError => e
  FileUtils.rm_f(declaration_path)
  fail!(e.message)
rescue StandardError => e
  FileUtils.rm_f(declaration_path)
  fail!("unexpected packaging failure: #{e.class}: #{e.message}")
end
