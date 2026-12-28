# Installs MIMRY with Homebrew from this repository:
#   brew tap jbacalso24/mimry https://github.com/jbacalso24/mimry
#   brew install mimry
class Mimry < Formula
  desc "Local repository memory for AI coding agents"
  homepage "https://jbacalso24.github.io/mimry/"
  url "https://github.com/jbacalso24/mimry.git", tag: "v0.11.6"
  license "MIT"

  depends_on "python@3.13"

  def install
    system Formula["python@3.13"].opt_bin/"python3.13", "-m", "venv", libexec
    system libexec/"bin/python", "-m", "pip", "install", "."
    bin.install_symlink libexec/"bin/mimry"
  end

  test do
    assert_match version.to_s, shell_output("#{bin}/mimry --version")
  end
end
