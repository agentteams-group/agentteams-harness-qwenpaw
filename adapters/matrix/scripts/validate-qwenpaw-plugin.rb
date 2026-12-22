#!/usr/bin/env ruby
# frozen_string_literal: true

require "json"
require "open3"
require "pathname"
require "tmpdir"

abort("usage: validate-qwenpaw-plugin.rb <generated-plugin-dir>") if ARGV.empty?

package_dir = Pathname.new(ARGV[0]).expand_path

def fail!(message)
  warn "ERROR: #{message}"
  exit 1
end

def assert_file(path)
  fail!("missing file: #{path}") unless path.file?
end

def assert_dir(path)
  fail!("missing directory: #{path}") unless path.directory?
end

def py_compile(path)
  Dir.mktmpdir("agentteams-matrix-pycache-") do |cache_dir|
    stdout, stderr, status = Open3.capture3(
      { "PYTHONPYCACHEPREFIX" => cache_dir },
      "python3",
      "-m",
      "py_compile",
      path.to_s
    )
    fail!("#{path} syntax check failed: #{stderr}#{stdout}") unless status.success?
  end
end

assert_dir(package_dir)
plugin_json = package_dir / "plugin.json"
plugin_py = package_dir / "plugin.py"
matrix_dir = package_dir / "agentteams_matrix"
core_dir = package_dir / "core"

assert_file(plugin_json)
assert_file(plugin_py)
assert_dir(matrix_dir)
assert_dir(core_dir)

manifest = JSON.parse(plugin_json.read)
fail!("plugin id must be agentteams-matrix-channel") unless manifest["id"] == "agentteams-matrix-channel"
fail!("plugin type must be channel") unless manifest["type"] == "channel"
fail!("backend entry must be plugin.py") unless manifest.dig("entry", "backend") == "plugin.py"
fail!("plugin version is required") if manifest["version"].to_s.strip.empty?

fail!("top-level plugin.yaml must not be packaged for the Matrix channel") if (package_dir / "plugin.yaml").exist?
assert_file(matrix_dir / "channel.py")
assert_file(matrix_dir / "__init__.py")
assert_file(core_dir / "core.py")
assert_file(core_dir / "interfaces.py")

py_compile(plugin_py)
py_compile(matrix_dir / "channel.py")
py_compile(core_dir / "core.py")

puts "ok: qwenpaw agentteams-matrix-channel #{manifest["version"]}"