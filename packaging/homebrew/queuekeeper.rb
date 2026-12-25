# Queuekeeper's formula for a Homebrew tap: the core and every plugin of one release, from its source archive.
#
# This is a template. `python3 tools/release.py formula X.Y.Z` writes the formula of a published release from it, with
# its archive's address and checksum, which no commit of the release can hold (vocaro/queuekeeper#679).
class Queuekeeper < Formula
  desc "Merge queue and build farm for one developer's agents, on their own Macs"
  homepage "https://github.com/vocaro/queuekeeper"
  url "@URL@"
  sha256 "@SHA256@"
  license "Apache-2.0"

  depends_on :macos
  depends_on "python@3.14"

  def install
    # .gitignore too: Queuekeeper keeps these files as a commit, and Python writes bytecode beside them.
    libexec.install ".gitignore", Dir["*"] - %w[AGENTS.md CONTRIBUTING.md SECURITY.md assets packaging queuekeeper.json
                                              tests tools]
    prefix.install_symlink Dir[libexec/"{CHANGELOG,LICENSE,NOTICE,README,THIRD_PARTY_NOTICES}*"]

    # Tells Queuekeeper that Homebrew installed this folder and will replace it (queuekeeper.packaged). `path` names
    # the folder of whichever version is installed.
    (libexec/"queuekeeper-install.json").write <<~JSON
      {"path": "#{opt_libexec}", "update": "brew upgrade queuekeeper"}
    JSON

    (bin/"qk").write <<~SH
      #!/bin/sh
      exec "#{Formula["python@3.14"].opt_bin}/python3.14" "#{opt_libexec}/bin/qk" "$@"
    SH
    chmod 0755, bin/"qk"
  end

  def caveats
    <<~EOS
      The first `qk` command prepares this release for your account and, unless its limits file already sets
      one, gives this Mac a CPU limit of 70%.
      To set up a project, see "Configure a project" in:
        #{opt_libexec}/doc/user_guide.md
    EOS
  end

  test do
    # Admission's own records, which otherwise go in the account's Library.
    ENV["HEAVY_SLOT_DIR"] = testpath/"slots"
    ENV["QUEUEKEEPER_GATE_LOCK_FILE"] = testpath/"gate"
    assert_equal version.to_s, shell_output("#{bin}/qk --version").strip
    assert_match "queuekeeper_apple", shell_output("#{bin}/qk python-path queuekeeper_apple.devices --json")
  end
end
