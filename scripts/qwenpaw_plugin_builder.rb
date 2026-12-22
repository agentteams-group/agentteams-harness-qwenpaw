# frozen_string_literal: true

require "digest"
require "fileutils"
require "json"
require "open3"
require "pathname"
require "rbconfig"
require "tmpdir"
require "yaml"

# Build QwenPaw-native plugin archives from a runtime-neutral AgentTeamPlugin
# bundle directory (plugin.yaml + prompts/ + skills/ + mcp/).
#
# The Harness owns adapter resolution and the native archive layout: each
# supported plugin maps to adapters/<metadata.name>/, whose adapter.json
# declares the adapter files, asset transforms and QwenPaw plugin.json
# metadata. Callers pass only the generic bundle directory; they never need to
# know adapter paths, ZIP layout or native metadata.
module QwenPawPluginBuilder
  HARNESS_NAME = "qwenpaw"
  ADAPTER_CONFIG = "adapter.json"
  BUNDLE_ENTRIES = %w[plugin.yaml prompts skills mcp].freeze
  SKIPPED_BASENAMES = %w[__pycache__ .DS_Store].freeze
  SAFE_NAME = /\A[A-Za-z0-9][A-Za-z0-9._-]*\z/.freeze
  SAFE_VERSION = /\A[A-Za-z0-9][A-Za-z0-9.+_-]*\z/.freeze

  class BuildError < StandardError; end

  module_function

  def harness_root
    Pathname.new(__dir__).parent.expand_path
  end

  def adapters_root
    harness_root / "adapters"
  end

  def resolve_plugin_root(path)
    path = Pathname.new(path.to_s).expand_path
    return path if path.directory?
    return path.dirname if path.file?
    return path.dirname if path.basename.to_s.end_with?(".yaml", ".yml")
    path
  end

  def read_manifest(manifest_path)
    raise BuildError, "missing plugin manifest: #{manifest_path}" unless manifest_path.file?

    begin
      manifest = YAML.load_file(manifest_path.to_s)
    rescue StandardError => e
      raise BuildError, "invalid plugin manifest #{manifest_path}: #{e.message}"
    end
    raise BuildError, "invalid plugin manifest #{manifest_path}: expected a mapping" unless manifest.is_a?(Hash)

    metadata = manifest["metadata"]
    raise BuildError, "missing metadata in plugin manifest: #{manifest_path}" unless metadata.is_a?(Hash)

    name = metadata["name"].to_s.strip
    version = metadata["version"].to_s.strip
    raise BuildError, "missing metadata.name in plugin manifest: #{manifest_path}" if name.empty?
    raise BuildError, "missing metadata.version in plugin manifest: #{manifest_path}" if version.empty?
    raise BuildError, "unsafe metadata.name in plugin manifest: #{name.inspect}" unless SAFE_NAME.match?(name)
    raise BuildError, "unsafe metadata.version in plugin manifest: #{version.inspect}" unless SAFE_VERSION.match?(version)

    [manifest, name, version]
  end

  # Resolve the generic bundle directory and read its plugin identity.
  def plugin_metadata(plugin_dir)
    plugin_root = resolve_plugin_root(plugin_dir)
    _manifest, name, version = read_manifest(plugin_root / "plugin.yaml")
    { plugin_root: plugin_root, name: name, version: version }
  end

  def resolve_adapter_root(name, explicit = nil)
    if explicit
      root = Pathname.new(explicit.to_s).expand_path
      raise BuildError, "missing QwenPaw adapter: #{root}" unless root.directory?
      return root
    end

    root = adapters_root / name
    unless root.directory?
      available = Dir.glob((adapters_root / "*" / ADAPTER_CONFIG).to_s).map do |path|
        File.basename(File.dirname(path))
      end.sort
      hint = available.empty? ? "none" : available.join(", ")
      raise BuildError, "no QwenPaw adapter for plugin '#{name}' in #{adapters_root} (available adapters: #{hint})"
    end
    root
  end

  def load_adapter_config(adapter_root, name)
    config_path = adapter_root / ADAPTER_CONFIG
    raise BuildError, "missing QwenPaw adapter configuration: #{config_path}" unless config_path.file?

    begin
      config = JSON.parse(File.read(config_path.to_s, encoding: "UTF-8"))
    rescue StandardError => e
      raise BuildError, "invalid QwenPaw adapter configuration #{config_path}: #{e.message}"
    end
    raise BuildError, "invalid QwenPaw adapter configuration #{config_path}: expected an object" unless config.is_a?(Hash)

    adapter_name = config["plugin"].to_s.strip
    unless adapter_name.empty? || adapter_name == name
      raise BuildError, "QwenPaw adapter #{adapter_root} builds '#{adapter_name}', not '#{name}'"
    end

    plugin_manifest = config["manifest"]
    raise BuildError, "missing manifest metadata in #{config_path}" unless plugin_manifest.is_a?(Hash)

    manifest_id = plugin_manifest["id"].to_s.strip
    unless manifest_id == name
      raise BuildError, "QwenPaw adapter #{adapter_root} manifest id '#{manifest_id}' does not match plugin '#{name}'"
    end
    config
  end

  def build(plugin_dir:, out_dir:, adapter_root: nil)
    plugin_root = resolve_plugin_root(plugin_dir)
    manifest_path = plugin_root / "plugin.yaml"
    _manifest, name, version = read_manifest(manifest_path)

    adapter_root = resolve_adapter_root(name, adapter_root)
    config = load_adapter_config(adapter_root, name)

    out_dir = Pathname.new(out_dir.to_s).expand_path
    out_dir.mkpath
    package_name = "#{name}-qwenpaw-#{version}"
    out_zip = out_dir / "#{package_name}.zip"
    stable_zip = out_dir / "#{name}-qwenpaw.zip"
    FileUtils.rm_f(out_zip)

    build_package(plugin_root, adapter_root, config, name, version, package_name, out_zip)
    FileUtils.cp(out_zip, stable_zip)

    {
      name: name,
      version: version,
      package_name: package_name,
      versioned_zip: out_zip.to_s,
      stable_zip: stable_zip.to_s
    }
  end

  def build_package(plugin_root, adapter_root, config, name, version, package_name, out_zip)
    asset_dir_name = (config["assetDir"] || name).to_s
    if asset_dir_name.empty? || asset_dir_name.include?("/") || asset_dir_name == "." || asset_dir_name == ".."
      raise BuildError, "unsafe adapter assetDir: #{asset_dir_name.inspect}"
    end
    adapter_files = Array(config["copy"]).map(&:to_s)
    raise BuildError, "QwenPaw adapter #{adapter_root} declares no adapter files (copy)" if adapter_files.empty?

    plugin_manifest = config.fetch("manifest")
    begin
      qwenpaw_manifest = {
        "id" => plugin_manifest.fetch("id"),
        "name" => plugin_manifest.fetch("name"),
        "version" => version,
        "type" => plugin_manifest.fetch("type", "general"),
        "description" => plugin_manifest.fetch("description"),
        "author" => plugin_manifest.fetch("author", "AgentTeams"),
        "entry" => plugin_manifest.fetch("entry", { "backend" => "plugin.py" }),
        "dependencies" => plugin_manifest.fetch("dependencies", []),
        "min_version" => plugin_manifest.fetch("min_version"),
        "qwenpaw_version" => plugin_manifest.fetch("qwenpaw_version"),
        "meta" => plugin_manifest.fetch("meta", {})
      }
    rescue KeyError => e
      raise BuildError, "QwenPaw adapter #{adapter_root} manifest is missing #{e.message}"
    end

    Dir.mktmpdir("#{name}-qwenpaw-") do |tmp|
      tmp_root = Pathname.new(tmp)
      staging = tmp_root / package_name
      asset_dir = staging / asset_dir_name
      staging.mkpath
      asset_dir.mkpath

      BUNDLE_ENTRIES.each do |entry|
        copy_entry(plugin_root, asset_dir, entry, "plugin bundle entry")
      end
      apply_public_skills(plugin_root, asset_dir, config["publicSkills"])
      apply_skill_aliases(plugin_root, asset_dir, config["skillAliases"])
      adapter_files.each do |entry|
        copy_entry(adapter_root, staging, entry, "QwenPaw adapter file")
      end

      (staging / "plugin.json").write(
        JSON.pretty_generate(qwenpaw_manifest) + "\n",
        mode: "w",
        encoding: "UTF-8"
      )

      prune_generated(staging)
      run_validator(adapter_root, config, staging, name, version)
      zip_dir(tmp_root, package_name, out_zip)
    end
  end

  def copy_entry(source_root, target_root, entry, label)
    src = source_root / entry
    raise BuildError, "missing #{label}: #{src}" unless src.exist?

    dst = target_root / entry
    if src.directory?
      FileUtils.mkdir_p(dst)
      entries = Dir.glob((src / "*").to_s, File::FNM_DOTMATCH).reject do |path|
        [".", ".."].include?(File.basename(path))
      end
      FileUtils.cp_r(entries, dst)
    else
      FileUtils.mkdir_p(dst.dirname)
      FileUtils.cp(src, dst)
    end
  end

  def apply_public_skills(plugin_root, asset_dir, public_skills)
    return if public_skills.nil?

    raise BuildError, "invalid publicSkills adapter configuration" unless public_skills.is_a?(Hash)

    target = public_skills["target"].to_s
    raise BuildError, "missing publicSkills.target in adapter configuration" if target.empty? || target.include?("/")

    sources = Array(public_skills["sources"]).map(&:to_s).reject(&:empty?)
    raise BuildError, "missing publicSkills.sources in adapter configuration" if sources.empty?

    public_dir = asset_dir / target
    public_dir.mkpath
    sources.each do |pattern|
      matches = Dir.glob((plugin_root / pattern).to_s).sort
      raise BuildError, "plugin bundle has no entries for publicSkills source: #{pattern}" if matches.empty?

      matches.each do |skill|
        FileUtils.cp_r(skill, public_dir)
      end
    end
  end

  def apply_skill_aliases(plugin_root, asset_dir, aliases)
    Array(aliases).each do |entry|
      unless entry.is_a?(Hash)
        raise BuildError, "invalid skillAliases entry in adapter configuration"
      end

      source = entry["source"].to_s
      target_dir = entry["targetDir"].to_s
      raise BuildError, "missing skillAliases source/targetDir in adapter configuration" if source.empty? || target_dir.empty?

      src = plugin_root / source
      raise BuildError, "missing plugin bundle entry: #{src}" unless src.exist?

      dest = asset_dir / target_dir
      FileUtils.mkdir_p(dest)
      FileUtils.cp_r(src.to_s, dest.to_s)
    end
  end

  def prune_generated(path)
    Dir.glob((path / "**/*").to_s, File::FNM_DOTMATCH).each do |item|
      base = File.basename(item)
      FileUtils.rm_rf(item) if SKIPPED_BASENAMES.include?(base) || base.end_with?(".pyc")
    end
  end

  def run_validator(adapter_root, config, staging, name, version)
    validate = config["validate"].to_s.strip
    return if validate.empty?

    script = adapter_root / validate
    raise BuildError, "missing QwenPaw adapter validator: #{script}" unless script.file?

    return if system(RbConfig.ruby, script.to_s, staging.to_s)

    raise BuildError, "qwenpaw plugin validation failed for #{name} #{version}"
  end

  def zip_dir(root, package_name, out_path)
    FileUtils.rm_f(out_path)
    if system("zip", "-v", out: File::NULL, err: File::NULL)
      ok = Dir.chdir(root.to_s) do
        system("zip", "-qry", out_path.to_s, package_name)
      end
      raise BuildError, "zip failed for #{package_name}" unless ok

      return
    end

    python = <<~PY
      import os, zipfile
      root = #{root.to_s.dump}
      package = #{package_name.dump}
      out = #{out_path.to_s.dump}
      with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
          base = os.path.join(root, package)
          for dirpath, _, filenames in os.walk(base):
              for filename in filenames:
                  path = os.path.join(dirpath, filename)
                  rel = os.path.relpath(path, root)
                  zf.write(path, rel)
    PY
    begin
      stdout, stderr, status = Open3.capture3("python3", "-c", python)
    rescue Errno::ENOENT
      raise BuildError, "neither zip nor python3 is available to build #{package_name}.zip"
    end
    raise BuildError, "python zip failed: #{stderr}#{stdout}" unless status.success?
  end

  def sha256(path)
    Digest::SHA256.file(path.to_s).hexdigest
  end

  def harness_revision(root = harness_root)
    begin
      stdout, _stderr, status = Open3.capture3("git", "-C", root.to_s, "rev-parse", "HEAD")
      return stdout.strip if status.success? && !stdout.strip.empty?
    rescue Errno::ENOENT
      nil
    end
    override = ENV["HARNESS_REVISION"].to_s.strip
    override.empty? ? nil : override
  end
end
