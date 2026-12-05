using System.Text.Json;
using ShadowWhispr.Models;
using ShadowWhispr.Services;
using Xunit;

namespace ShadowWhispr.Tests;

public sealed class SpeechGpuSelectionTests
{
    [Theory]
    [InlineData("GPU-66b7edcb-36b9-bed3-375c-b9763c8f009e")]
    [InlineData("auto")]
    public void ChoiceSurvivesSavingAndReloading(string gpuId)
    {
        var saved = JsonSerializer.Serialize(new AppSettings { SpeechGpuId = gpuId });

        Assert.Equal(gpuId, JsonSerializer.Deserialize<AppSettings>(saved)!.SpeechGpuId);
    }

    [Fact]
    public void OlderSettingsKeepUsingTheExistingGpuPreference()
    {
        var settings = JsonSerializer.Deserialize<AppSettings>("""{"Hotkey":"Right Ctrl"}""");

        Assert.Null(settings!.SpeechGpuId);
    }

    [Fact]
    public void IdenticalCardsCanBeSelectedIndependently()
    {
        var options = SpeechGpuDiscovery.Parse("""
            0, GPU-66b7edcb-36b9-bed3-375c-b9763c8f009e, NVIDIA GeForce RTX 4070 Ti
            1, GPU-04a1ec83-d7c0-b3ff-5bbf-03e627fa157b, NVIDIA GeForce RTX 4070 Ti
            """);

        Assert.Collection(options,
            first => Assert.Equal(("GPU-66b7edcb-36b9-bed3-375c-b9763c8f009e", "NVIDIA GeForce RTX 4070 Ti (GPU 0)"), (first.Id, first.Name)),
            second => Assert.Equal(("GPU-04a1ec83-d7c0-b3ff-5bbf-03e627fa157b", "NVIDIA GeForce RTX 4070 Ti (GPU 1)"), (second.Id, second.Name)));
    }
}
